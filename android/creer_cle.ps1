# Crée la clé de signature de l'appli Android CV Matcher et l'enregistre dans
# les secrets GitHub du dépôt (pour que GitHub Actions signe les APK).
# À lancer UNE SEULE FOIS, dans PowerShell, depuis le dossier du projet :
#     powershell -ExecutionPolicy Bypass -File android\creer_cle.ps1
#
# La clé est rangée HORS du projet (jamais envoyée sur GitHub) :
#     %USERPROFILE%\cles-android\cvmatcher.p12
# Gardez-en une copie avec le mot de passe : sans elle, impossible de publier une
# mise à jour que le téléphone accepte (il faudrait désinstaller l'appli).

$ErrorActionPreference = "Stop"
$depot   = "on4xav/cvmatcher"
$alias   = "cvmatcher"
$openssl = "C:\Program Files\Git\usr\bin\openssl.exe"
$dossier = Join-Path $env:USERPROFILE "cles-android"
$cle     = Join-Path $dossier "cvmatcher.p12"

if (-not (Test-Path $openssl)) { throw "OpenSSL introuvable ($openssl). Git pour Windows est-il installé ?" }
gh auth status *> $null
if ($LASTEXITCODE -ne 0) { throw "GitHub CLI n'est pas connecté : lancez 'gh auth login'." }
if (Test-Path $cle) { throw "Une clé existe déjà : $cle. Supprimez-la vous-même si vous voulez vraiment la remplacer." }

function Lire-MotDePasse([string]$invite) {
    $s = Read-Host $invite -AsSecureString
    $p = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)
    try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($p) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($p) }
}

$mdp = Lire-MotDePasse "Choisissez un mot de passe pour la clé (8 caractères minimum)"
if ($mdp.Length -lt 8) { throw "Mot de passe trop court." }
if ($mdp -ne (Lire-MotDePasse "Retapez-le")) { throw "Les deux mots de passe sont différents." }

New-Item -ItemType Directory -Force $dossier | Out-Null
$tmp = Join-Path $env:TEMP ("cvm-" + [guid]::NewGuid())
New-Item -ItemType Directory $tmp | Out-Null
try {
    Write-Host "== Création de la clé (valable 27 ans)"
    & $openssl req -x509 -newkey rsa:2048 -nodes -days 10000 -subj "/CN=CV Matcher/O=on4xav" `
        -keyout "$tmp\cle.pem" -out "$tmp\cert.pem" 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Échec de la création du certificat." }
    $env:CVM_MDP = $mdp
    & $openssl pkcs12 -export -name $alias -inkey "$tmp\cle.pem" -in "$tmp\cert.pem" -out $cle -passout env:CVM_MDP
    if ($LASTEXITCODE -ne 0) { throw "Échec de la création du fichier de clé." }
} finally {
    Remove-Item Env:\CVM_MDP -ErrorAction SilentlyContinue
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
}

Write-Host "== Enregistrement dans les secrets GitHub de $depot"
$b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($cle))
gh secret set KEYSTORE_BASE64   -R $depot --body $b64
gh secret set KEYSTORE_PASSWORD -R $depot --body $mdp
gh secret set KEY_PASSWORD      -R $depot --body $mdp
gh secret set KEY_ALIAS         -R $depot --body $alias
$mdp = $null

Write-Host ""
Write-Host "C'est fait. Clé : $cle"
Write-Host "IMPORTANT : sauvegardez ce fichier ET son mot de passe (clé USB, gestionnaire de mots de passe)."
Write-Host "Ensuite, relancez la compilation : gh workflow run android.yml -R $depot"
