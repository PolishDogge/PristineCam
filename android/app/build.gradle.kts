plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.pristinecam"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.pristinecam"
        minSdk = 24
        targetSdk = 34
        versionCode = 2
        versionName = "1.2"
    }

    signingConfigs {
        create("release") {
            val ksFile = System.getenv("PRISTINE_KEYSTORE_FILE")
            val ksPass = System.getenv("PRISTINE_KEYSTORE_PASS")
            if (!ksFile.isNullOrBlank() && !ksPass.isNullOrBlank()) {
                storeFile = file(ksFile)
                storePassword = ksPass
                keyAlias = System.getenv("PRISTINE_KEY_ALIAS") ?: "pristine"
                keyPassword = ksPass
            }
        }
    }

    buildTypes {
        release {
            val relSigning = signingConfigs.getByName("release")
            if (relSigning.storeFile != null) {
                signingConfig = relSigning
            }
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        compose = true
    }

    composeOptions {
        kotlinCompilerExtensionVersion = "1.5.14"
    }

    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
    }
}

dependencies {
    // ── Compose BOM ────────────────────────────────────────────────────────────
    val composeBom = platform("androidx.compose:compose-bom:2024.05.00")
    implementation(composeBom)
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-graphics")
    implementation("androidx.compose.ui:ui-tooling-preview")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.material:material-icons-extended")
    debugImplementation("androidx.compose.ui:ui-tooling")

    // ── Activity ───────────────────────────────────────────────────────────────
    implementation("androidx.activity:activity-compose:1.9.0")
    implementation("androidx.core:core-ktx:1.13.1")

    // ── CameraX ────────────────────────────────────────────────────────────────
    val cameraXVersion = "1.3.4"
    implementation("androidx.camera:camera-core:$cameraXVersion")
    implementation("androidx.camera:camera-camera2:$cameraXVersion")
    implementation("androidx.camera:camera-lifecycle:$cameraXVersion")
    implementation("androidx.camera:camera-view:$cameraXVersion")

    // ── NanoHTTPD ──────────────────────────────────────────────────────────────
    implementation("org.nanohttpd:nanohttpd:2.3.1")

    // ── Lifecycle ──────────────────────────────────────────────────────────────
    implementation("androidx.lifecycle:lifecycle-service:2.8.1")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.1")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.8.1")

    testImplementation("junit:junit:4.13.2")
}
