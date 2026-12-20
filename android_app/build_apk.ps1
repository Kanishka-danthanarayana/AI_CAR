$ErrorActionPreference = "Stop"

$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $AppDir
$JdkBin = "C:\Program Files (x86)\Android\openjdk\jdk-17.0.12\bin"
$SdkDir = Join-Path $env:LOCALAPPDATA "Android\Sdk"
$BuildTools = Join-Path $SdkDir "build-tools\35.0.0"
$AndroidJar = Join-Path $SdkDir "platforms\android-35\android.jar"

$Aapt2 = Join-Path $BuildTools "aapt2.exe"
$ZipAlign = Join-Path $BuildTools "zipalign.exe"
$D8 = Join-Path $BuildTools "d8.bat"
$ApkSigner = Join-Path $BuildTools "apksigner.bat"
$Javac = Join-Path $JdkBin "javac.exe"
$Keytool = Join-Path $JdkBin "keytool.exe"

$env:JAVA_HOME = Split-Path -Parent $JdkBin
$env:PATH = "$JdkBin;$BuildTools;$env:PATH"

$BuildDir = Join-Path $AppDir "build"
$AssetsDir = Join-Path $AppDir "assets"
$GenDir = Join-Path $BuildDir "gen"
$ClassesDir = Join-Path $BuildDir "classes"
$DexDir = Join-Path $BuildDir "dex"
$Keystore = Join-Path $AppDir "debug.keystore"
$OutApk = Join-Path $AppDir "BeeCar.apk"

foreach ($req in @($Aapt2, $ZipAlign, $D8, $ApkSigner, $Javac, $Keytool, $AndroidJar)) {
  if (-not (Test-Path $req)) { throw "Missing tool: $req" }
}

if (Test-Path $BuildDir) { Remove-Item -Recurse -Force $BuildDir }
New-Item -ItemType Directory -Force -Path $BuildDir, $AssetsDir, $GenDir, $ClassesDir, $DexDir | Out-Null

Write-Host "[1/6] Extracting _PHONE_HTML -> assets/phone.html"
$PyExtract = @'
import ast, pathlib, sys
repo = pathlib.Path(sys.argv[1])
src = (repo / "car" / "vision" / "stream.py").read_text(encoding="utf-8")
tree = ast.parse(src)
html = None
for node in tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id == "_PHONE_HTML":
                html = ast.literal_eval(node.value)
if not html:
    raise SystemExit("_PHONE_HTML not found")
out = repo / "android_app" / "assets" / "phone.html"
out.write_text(html, encoding="utf-8")
print(f"Wrote {len(html)} chars to {out}")
'@
$PyExtract | python - $RepoRoot
if ($LASTEXITCODE -ne 0) { throw "Failed extracting _PHONE_HTML" }

Write-Host "[2/6] Compiling resources with aapt2"
& $Aapt2 compile --dir (Join-Path $AppDir "res") -o (Join-Path $BuildDir "res.zip")
if ($LASTEXITCODE -ne 0) { throw "aapt2 compile failed" }

& $Aapt2 link -o (Join-Path $BuildDir "unsigned.apk") `
  -I $AndroidJar `
  --manifest (Join-Path $AppDir "AndroidManifest.xml") `
  -A $AssetsDir `
  --java $GenDir `
  (Join-Path $BuildDir "res.zip")
if ($LASTEXITCODE -ne 0) { throw "aapt2 link failed" }

Write-Host "[3/6] Compiling Java sources"
$JavaFiles = @(Get-ChildItem -Path (Join-Path $AppDir "src\com\bee\car") -Filter "*.java" | ForEach-Object { $_.FullName })
$JavaFiles += (Join-Path $GenDir "com\bee\car\R.java")
& $Javac --release 11 -classpath $AndroidJar -d $ClassesDir $JavaFiles
if ($LASTEXITCODE -ne 0) { throw "javac failed" }

Write-Host "[4/6] Converting bytecode to DEX with d8"
$ClassFiles = Get-ChildItem -Path $ClassesDir -Recurse -Filter "*.class" | ForEach-Object { $_.FullName }
& $D8 --lib $AndroidJar --min-api 26 --output $DexDir $ClassFiles
if ($LASTEXITCODE -ne 0) { throw "d8 failed" }

Write-Host "[5/6] Packaging classes.dex and aligning APK"
$PyAddDex = @'
import sys, zipfile
apk_path, dex_path = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(apk_path, "a") as zf:
    zf.write(dex_path, arcname="classes.dex", compress_type=zipfile.ZIP_DEFLATED)
'@
$PyAddDex | python - (Join-Path $BuildDir "unsigned.apk") (Join-Path $DexDir "classes.dex")
if ($LASTEXITCODE -ne 0) { throw "Adding classes.dex failed" }

& $ZipAlign -p -f 4 (Join-Path $BuildDir "unsigned.apk") (Join-Path $BuildDir "aligned.apk")
if ($LASTEXITCODE -ne 0) { throw "zipalign failed" }

Write-Host "[6/6] Signing and verifying BeeCar.apk"
if (-not (Test-Path $Keystore)) {
  & $Keytool -genkeypair -v -keystore $Keystore -storepass beecar123 -keypass beecar123 `
    -alias beecar -keyalg RSA -keysize 2048 -validity 10000 `
    -dname "CN=Bee Car,O=Kanishka,C=LK"
  if ($LASTEXITCODE -ne 0) { throw "keytool failed" }
}

& $ApkSigner sign --ks $Keystore --ks-pass pass:beecar123 --key-pass pass:beecar123 `
  --ks-key-alias beecar --out $OutApk (Join-Path $BuildDir "aligned.apk")
if ($LASTEXITCODE -ne 0) { throw "apksigner sign failed" }

& $ApkSigner verify --print-certs $OutApk
if ($LASTEXITCODE -ne 0) { throw "apksigner verify failed" }

$SizeKB = [math]::Round((Get-Item $OutApk).Length / 1024, 1)
Write-Host "SUCCESS: Built $OutApk ($SizeKB KB)"
