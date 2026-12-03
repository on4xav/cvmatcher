package be.on4xav.cvmatcher

import android.Manifest
import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.net.Uri
import android.os.Bundle
import android.provider.MediaStore
import android.provider.OpenableColumns
import android.util.Log
import android.webkit.ConsoleMessage
import android.view.View
import android.webkit.CookieManager
import android.webkit.GeolocationPermissions
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.ProgressBar
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import java.io.File

/**
 * CV Matcher : le site du Raspberry (HTTPS) affiché en plein écran, avec ce qu'un
 * navigateur ne fait pas bien dans une appli :
 *  - choisir le CV (fichier PDF ou photo prise avec l'appareil photo) ;
 *  - donner la position du téléphone à la page ;
 *  - ouvrir les offres du Forem dans le navigateur.
 * Le site se met à jour tout seul : l'appli n'affiche que ce que sert le Raspberry.
 */
class MainActivity : AppCompatActivity() {

    private lateinit var web: WebView
    private lateinit var chargement: ProgressBar
    private val adresse: Uri = Uri.parse(BuildConfig.ADRESSE)

    // --- Choix du CV ---------------------------------------------------------
    private var rappelFichier: ValueCallback<Array<Uri>>? = null
    private var photo: File? = null

    private val choisirFichier =
        registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { res ->
            val rappel = rappelFichier ?: return@registerForActivityResult
            rappelFichier = null
            val donnees = res.data?.data
            val p = photo
            when {
                res.resultCode != RESULT_OK -> rappel.onReceiveValue(null)
                donnees != null -> Thread {                              // fichier choisi
                    // Copie dans le dossier de l'appli : le moteur web n'arrive pas toujours
                    // à relire au moment de l'envoi un fichier venant d'une autre appli
                    // (Téléchargements, Drive, Gmail...) -> « Connexion impossible ».
                    val copie = copierPourEnvoi(donnees) ?: donnees
                    runOnUiThread { rappel.onReceiveValue(arrayOf(copie)) }
                }.start()
                p != null && p.length() > 0 ->                           // photo prise
                    rappel.onReceiveValue(arrayOf(FileProvider.getUriForFile(this, "$packageName.fileprovider", p)))
                else -> rappel.onReceiveValue(null)
            }
        }

    /** Copie le CV choisi dans le cache de l'appli, avec un nom qui garde son extension. */
    private fun copierPourEnvoi(source: Uri): Uri? = try {
        var nom = "cv"
        contentResolver.query(source, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
            if (c.moveToFirst() && !c.isNull(0)) nom = c.getString(0)
        }
        val type = contentResolver.getType(source).orEmpty()
        if (!Regex("\\.(pdf|jpe?g|png)$", RegexOption.IGNORE_CASE).containsMatchIn(nom)) {
            nom += when {
                type == "application/pdf" -> ".pdf"
                type == "image/png" -> ".png"
                type.startsWith("image/") -> ".jpg"
                else -> ".pdf"
            }
        }
        nom = nom.replace(Regex("[^\\w.\\- ]"), "_").take(80)
        val dossier = File(cacheDir, "photos").apply { mkdirs() }
        val dest = File(dossier, nom)
        val entree = contentResolver.openInputStream(source) ?: throw java.io.IOException("illisible")
        entree.use { i -> dest.outputStream().use { o -> i.copyTo(o) } }
        FileProvider.getUriForFile(this, "$packageName.fileprovider", dest)
    } catch (e: Exception) {
        Log.w("CVMatcher", "Copie du CV impossible", e)
        null
    }

    // --- Position ------------------------------------------------------------
    private var geoOrigine: String? = null
    private var geoRappel: GeolocationPermissions.Callback? = null

    private val demanderPosition =
        registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { r ->
            geoRappel?.invoke(geoOrigine, r.values.any { it }, false)
            geoRappel = null
            geoOrigine = null
        }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        effacerPhotos()

        web = WebView(this)
        chargement = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply {
            isIndeterminate = true
        }
        setContentView(FrameLayout(this).apply {
            addView(web, FrameLayout.LayoutParams(-1, -1))
            addView(chargement, FrameLayout.LayoutParams(-1, 12))
        })

        with(web.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            setGeolocationEnabled(true)
            allowFileAccess = false
            allowContentAccess = true
            userAgentString = "$userAgentString CVMatcherAndroid/${BuildConfig.VERSION_NAME}"
        }
        CookieManager.getInstance().setAcceptCookie(true)

        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                if (estLeSite(req.url)) return false
                ouvrirAilleurs(req.url)                                  // offres du Forem, etc.
                return true
            }

            override fun onPageStarted(view: WebView, url: String?, favicon: Bitmap?) {
                chargement.visibility = View.VISIBLE
            }

            override fun onPageFinished(view: WebView, url: String?) {
                chargement.visibility = View.GONE
            }

            override fun onReceivedError(view: WebView, req: WebResourceRequest, err: WebResourceError) {
                if (req.isForMainFrame) afficherHorsLigne()
            }
        }

        web.webChromeClient = object : WebChromeClient() {
            // Erreurs JavaScript de la page dans le journal Android (adb logcat -s CVMatcher)
            override fun onConsoleMessage(m: ConsoleMessage): Boolean {
                Log.i("CVMatcher", "${m.messageLevel()} ${m.message()} (${m.sourceId()}:${m.lineNumber()})")
                return true
            }

            override fun onShowFileChooser(
                view: WebView, rappel: ValueCallback<Array<Uri>>, params: FileChooserParams
            ): Boolean {
                rappelFichier?.onReceiveValue(null)
                rappelFichier = rappel
                return try {
                    choisirFichier.launch(intentionChoixCv())
                    true
                } catch (e: ActivityNotFoundException) {
                    rappelFichier = null
                    false
                }
            }

            override fun onGeolocationPermissionsShowPrompt(
                origin: String, rappel: GeolocationPermissions.Callback
            ) {
                if (!estLeSite(Uri.parse(origin))) { rappel.invoke(origin, false, false); return }
                val dejaAutorise = listOf(Manifest.permission.ACCESS_FINE_LOCATION,
                    Manifest.permission.ACCESS_COARSE_LOCATION).any {
                    ContextCompat.checkSelfPermission(this@MainActivity, it) == PackageManager.PERMISSION_GRANTED
                }
                if (dejaAutorise) { rappel.invoke(origin, true, false); return }
                geoOrigine = origin
                geoRappel = rappel
                demanderPosition.launch(arrayOf(Manifest.permission.ACCESS_FINE_LOCATION,
                    Manifest.permission.ACCESS_COARSE_LOCATION))
            }
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (web.canGoBack()) web.goBack() else finish()
            }
        })

        if (savedInstanceState == null) web.loadUrl(adresse.toString())
        else web.restoreState(savedInstanceState)
    }

    /** Sélecteur « Fichiers » (PDF, images) avec, en plus, l'appareil photo. */
    private fun intentionChoixCv(): Intent {
        effacerPhotos()   // le CV précédent (photo ou copie) n'a plus à rester sur le téléphone
        val fichiers = Intent(Intent.ACTION_GET_CONTENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE)
            type = "*/*"
            putExtra(Intent.EXTRA_MIME_TYPES, arrayOf("application/pdf", "image/jpeg", "image/png"))
        }
        val choix = Intent.createChooser(fichiers, "Choisir mon CV")

        val appareil = Intent(MediaStore.ACTION_IMAGE_CAPTURE)
        if (appareil.resolveActivity(packageManager) != null) {
            val dossier = File(cacheDir, "photos").apply { mkdirs() }
            val f = File(dossier, "cv-${System.currentTimeMillis()}.jpg")
            photo = f
            val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", f)
            appareil.putExtra(MediaStore.EXTRA_OUTPUT, uri)
            appareil.clipData = ClipData.newRawUri("", uri)   // transmet le droit d'écrire via le sélecteur
            appareil.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION or Intent.FLAG_GRANT_READ_URI_PERMISSION)
            choix.putExtra(Intent.EXTRA_INITIAL_INTENTS, arrayOf(appareil))
        } else {
            photo = null
        }
        return choix
    }

    private fun estLeSite(uri: Uri): Boolean =
        uri.scheme == adresse.scheme && uri.host == adresse.host && uri.port == adresse.port

    private fun ouvrirAilleurs(uri: Uri) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri))
        } catch (_: ActivityNotFoundException) {
        }
    }

    private fun afficherHorsLigne() {
        val page = """
            <html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
            <body style="font-family:sans-serif;background:#F6F5F1;color:#1C2430;padding:32px;text-align:center">
            <h2 style="color:#0B5E57">CV Matcher est injoignable</h2>
            <p>Vérifiez votre connexion Internet, puis réessayez.</p>
            <p><a href="${adresse}" style="display:inline-block;background:#0B5E57;color:#fff;
               padding:14px 28px;border-radius:12px;text-decoration:none;font-weight:bold">Réessayer</a></p>
            <p style="color:#4A5563;font-size:.85rem;margin-top:40px">Appli version ${BuildConfig.VERSION_NAME}</p>
            </body></html>""".trimIndent()
        web.loadDataWithBaseURL(adresse.toString(), page, "text/html", "utf-8", null)
    }

    /** La photo du CV ne reste pas sur le téléphone (même principe que le site). */
    private fun effacerPhotos() {
        File(cacheDir, "photos").listFiles()?.forEach { it.delete() }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        web.saveState(outState)
    }

    override fun onPause() {
        super.onPause()
        CookieManager.getInstance().flush()
    }

    override fun onDestroy() {
        if (isFinishing) effacerPhotos()
        web.destroy()
        super.onDestroy()
    }
}
