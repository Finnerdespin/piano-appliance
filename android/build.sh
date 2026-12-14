#!/usr/bin/env bash
# Build the Piano BT app with plain javac + aapt2/d8 (no Gradle needed).
# Requires: JDK, Android SDK platform 34 + build-tools 34 at $ANDROID_HOME
# (default ~/Android/sdk).  Output: build/piano.apk (debug-signed).
set -euo pipefail
cd "$(dirname "$0")"

SDK="${ANDROID_HOME:-$HOME/Android/sdk}"
BT="$(ls -d "$SDK"/build-tools/* | sort -V | tail -1)"
PLATFORM_JAR="$SDK/platforms/android-34/android.jar"
BUILD=build
rm -rf "$BUILD"
mkdir -p "$BUILD/classes" "$BUILD/dex" "$BUILD/gen"

find src -name '*.java' > "$BUILD/sources.txt"
javac --release 8 -cp "$PLATFORM_JAR" -d "$BUILD/classes" @"$BUILD/sources.txt"

"$BT/aapt2" compile --dir res -o "$BUILD/res.zip"
"$BT/aapt2" link -o "$BUILD/unsigned.apk" -I "$PLATFORM_JAR" \
  --manifest AndroidManifest.xml "$BUILD/res.zip" \
  --java "$BUILD/gen" --auto-add-overlay

jar cf "$BUILD/classes.jar" -C "$BUILD/classes" .
mkdir -p "$BUILD/dex"
"$BT/d8" --lib "$PLATFORM_JAR" --min-api 26 --output "$BUILD/dex" \
  "$BUILD/classes.jar"
(cd "$BUILD/dex" && zip -q ../unsigned.apk classes.dex)

"$BT/zipalign" -p -f 4 "$BUILD/unsigned.apk" "$BUILD/aligned.apk"

# Signing key lives outside the repo and outside /tmp so app upgrades keep
# installing over the previous version (a new key would force an uninstall).
KEYSTORE="${PIANO_ANDROID_KEYSTORE:-$HOME/.config/piano/android-debug.keystore}"
mkdir -p "$(dirname "$KEYSTORE")"
if [[ ! -f "$KEYSTORE" ]]; then
  keytool -genkeypair -keystore "$KEYSTORE" -alias androiddebugkey \
    -storepass android -keypass android -dname "CN=Android Debug,O=Android,C=US" \
    -keyalg RSA -keysize 2048 -validity 10000 >/dev/null 2>&1
fi
"$BT/apksigner" sign --ks "$KEYSTORE" --ks-pass pass:android \
  --key-pass pass:android --out "$BUILD/piano.apk" "$BUILD/aligned.apk"
"$BT/apksigner" verify "$BUILD/piano.apk"
# tracked copy: piano-selfupdate installs it so the panel can serve it
cp "$BUILD/piano.apk" piano.apk
echo "built $BUILD/piano.apk (copied to android/piano.apk)"
ls -lh "$BUILD/piano.apk"
