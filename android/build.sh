#!/usr/bin/env bash
# Usage: ./build.sh https://your-add-music-address   (needs a JDK and the Android SDK)
set -euo pipefail
cd "$(dirname "$0")"
url=${1:?give the address of your Music Importer}
sdk=${ANDROID_HOME:-$HOME/Android/Sdk}
bt=$(ls -d "$sdk"/build-tools/* | sort -V | tail -1)
jar=$(ls -d "$sdk"/platforms/android-* | sort -V | tail -1)/android.jar
key=${KEYSTORE:-$HOME/.music-importer-keys/release.jks}
rm -rf out && mkdir -p out/gen/app/addmusic out/classes
printf 'package app.addmusic;\nfinal class Config { static final String URL = "%s"; }\n' "${url%/}" > out/gen/app/addmusic/Config.java
"$bt/aapt2" compile --dir res -o out/res.zip
"$bt/aapt2" link -o out/unsigned.apk -I "$jar" --manifest AndroidManifest.xml out/res.zip
javac -nowarn --release 11 -classpath "$jar" -d out/classes src/app/addmusic/*.java out/gen/app/addmusic/Config.java
"$bt/d8" --min-api 26 --lib "$jar" --output out $(find out/classes -name '*.class')
(cd out && jar -uf unsigned.apk classes.dex)
"$bt/zipalign" -f 4 out/unsigned.apk out/aligned.apk
if [ ! -f "$key" ]; then  # keep this key: updates must be signed with the same one
  mkdir -p "$(dirname "$key")"
  keytool -genkeypair -keystore "$key" -storepass android -keypass android -alias app -keyalg RSA -keysize 2048 -validity 10000 -dname CN=AddMusic
  chmod 600 "$key"
fi
"$bt/apksigner" sign --ks "$key" --ks-pass pass:android --out out/add-music.apk out/aligned.apk
"$bt/apksigner" verify out/add-music.apk && echo "built out/add-music.apk"
