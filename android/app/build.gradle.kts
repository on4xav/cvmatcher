plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Numéro de version = numéro de compilation GitHub (1, 2, 3...) -> Obtainium voit chaque nouvelle version
val numeroBuild = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()
val fichierCle: String? = System.getenv("KEYSTORE_FILE")

android {
    namespace = "be.on4xav.cvmatcher"
    compileSdk = 34

    defaultConfig {
        applicationId = "be.on4xav.cvmatcher"
        minSdk = 26
        targetSdk = 34
        versionCode = numeroBuild
        versionName = "1.0.$numeroBuild"
        // Adresse du site CV Matcher (Raspberry, HTTPS)
        buildConfigField("String", "ADRESSE", "\"https://on4xav.duckdns.org:8443/\"")
    }

    signingConfigs {
        create("release") {
            if (fichierCle != null) {
                storeFile = file(fichierCle)
                storePassword = System.getenv("KEYSTORE_PASSWORD")
                keyAlias = System.getenv("KEY_ALIAS")
                keyPassword = System.getenv("KEY_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            if (fichierCle != null) signingConfig = signingConfigs.getByName("release")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }

    buildFeatures { buildConfig = true }

    lint {
        checkReleaseBuilds = false
        abortOnError = false
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")
}
