package com.bee.car;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothGatt;
import android.bluetooth.BluetoothGattCallback;
import android.bluetooth.BluetoothGattCharacteristic;
import android.bluetooth.BluetoothGattDescriptor;
import android.bluetooth.BluetoothGattService;
import android.bluetooth.BluetoothManager;
import android.bluetooth.BluetoothProfile;
import android.bluetooth.le.BluetoothLeScanner;
import android.bluetooth.le.ScanCallback;
import android.bluetooth.le.ScanFilter;
import android.bluetooth.le.ScanResult;
import android.bluetooth.le.ScanSettings;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.provider.Settings;
import android.graphics.Color;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelUuid;
import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.speech.tts.TextToSpeech;
import android.speech.tts.Voice;
import android.webkit.GeolocationPermissions;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.SslErrorHandler;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.UUID;

public class MainActivity extends Activity {
    private static final String PREFS_NAME = "bee_car_prefs";
    private static final String KEY_PI_HOST = "pi_host";
    private static final String KEY_CONN_MODE = "conn_mode";
    private static final String DEFAULT_PI_HOST = "192.168.8.38";
    private static final String MDNS_HOST = "orangepizero3w.local";
    private static final int DISCOVER_PORT = 8766;
    private static final int HTTP_PORT = 8080;
    private static final int HTTPS_PORT = 8443;
    private static final String OFFLINE_URL = "file:///android_asset/phone.html";
    private static final int REQ_PERMS = 1001;

    private static final UUID BEE_SVC_UUID = UUID.fromString("7b3e0001-b3e0-4c6a-9a11-7b3e00010000");
    private static final UUID BEE_CMD_UUID = UUID.fromString("7b3e0002-b3e0-4c6a-9a11-7b3e00010000");
    private static final UUID BEE_ST_UUID  = UUID.fromString("7b3e0003-b3e0-4c6a-9a11-7b3e00010000");
    private static final UUID CCCD_UUID    = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb");

    private WebView webView;
    private SharedPreferences prefs;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private volatile String currentHost = "";
    private volatile String connMode = "wifi";
    private volatile boolean offlineFallbackShown = false;
    private int bleRetries = 0;

    // BLE GATT
    private BluetoothGatt gatt;
    private BluetoothGattCharacteristic cmdChar;
    private BluetoothGattCharacteristic stChar;
    private BluetoothLeScanner activeScanner;
    private ScanCallback activeScanCb;
    private boolean bleConnected = false;
    private boolean scanning = false;
    private boolean notificationsEnabled = false;
    private Runnable scanTimeoutTask;
    private Runnable fallbackScanTask;

    // Native Audio (TTS + Wi-Fi PCM Mic + BLE SpeechRecognizer)
    private TextToSpeech tts;
    private volatile boolean ttsReady = false;
    private volatile boolean micRunning = false;
    private Thread micThread;
    private AudioRecord audioRecord;
    private SpeechRecognizer speechRecognizer;
    private boolean voiceListening = false;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        int bg = Color.parseColor("#0B0D11");
        getWindow().getDecorView().setBackgroundColor(bg);
        getWindow().setStatusBarColor(bg);
        getWindow().setNavigationBarColor(bg);

        prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        currentHost = prefs.getString(KEY_PI_HOST, DEFAULT_PI_HOST);
        connMode = "bt".equals(prefs.getString(KEY_CONN_MODE, "wifi")) ? "bt" : "wifi";

        tts = new TextToSpeech(this, status -> {
            if (status == TextToSpeech.SUCCESS) {
                int res = tts.setLanguage(Locale.US);
                ttsReady = res != TextToSpeech.LANG_MISSING_DATA && res != TextToSpeech.LANG_NOT_SUPPORTED;
                if (!ttsReady) {
                    tts.setLanguage(Locale.getDefault());
                    ttsReady = true;
                }
                selectMaleTtsVoice();
                tts.setPitch(0.84f);
                tts.setSpeechRate(0.95f);
            }
        });

        webView = new WebView(this);
        webView.setBackgroundColor(bg);
        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setMediaPlaybackRequiresUserGesture(false);
        ws.setGeolocationEnabled(true);
        ws.setAllowFileAccess(true);
        ws.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        ws.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.addJavascriptInterface(new BleBridge(), "BeeNativeBle");

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> {
                    List<String> granted = new ArrayList<>();
                    for (String res : request.getResources()) {
                        if (PermissionRequest.RESOURCE_AUDIO_CAPTURE.equals(res)) {
                            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                                granted.add(res);
                            } else {
                                requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQ_PERMS);
                            }
                        }
                    }
                    if (!granted.isEmpty()) {
                        request.grant(granted.toArray(new String[0]));
                    } else {
                        request.deny();
                    }
                });
            }

            @Override
            public void onGeolocationPermissionsShowPrompt(String origin, GeolocationPermissions.Callback callback) {
                callback.invoke(origin, true, false);
            }
        });

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
                String url = error.getUrl() != null ? error.getUrl() : "";
                String host = "";
                try {
                    host = android.net.Uri.parse(url).getHost();
                } catch (Exception ignored) {
                }
                if (isLocalPiHost(host)) {
                    handler.proceed();
                } else {
                    handler.cancel();
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request != null && request.isForMainFrame() && !offlineFallbackShown) {
                    offlineFallbackShown = true;
                    view.loadUrl(getOfflineUrl());
                }
            }
        });

        setContentView(webView);
        requestAppPermissions();
        if ("bt".equals(connMode)) {
            offlineFallbackShown = true;
            webView.loadUrl(getOfflineUrl());
            mainHandler.postDelayed(() -> {
                if ("bt".equals(connMode)) startBleConnect();
            }, 400);
        } else {
            discoverAndLoad();
        }
    }

    private void selectMaleTtsVoice() {
        if (tts == null) return;
        try {
            Set<Voice> voices = tts.getVoices();
            if (voices == null || voices.isEmpty()) return;
            String[] maleHints = new String[] {
                "en-us-x-iom", "en-us-x-tpd", "en-us-x-iol", "en-us-x-iob",
                "en-gb-x-rjs", "en-gb-x-gbd", "male", "man", "guy", "ryan"
            };
            Voice best = null;
            int bestScore = -1;
            for (Voice v : voices) {
                if (v == null || v.getLocale() == null) continue;
                String lang = v.getLocale().getLanguage();
                if (!"en".equalsIgnoreCase(lang)) continue;
                String name = v.getName() != null ? v.getName().toLowerCase(Locale.US) : "";
                boolean isMale = false;
                for (String hint : maleHints) {
                    if (name.contains(hint)) { isMale = true; break; }
                }
                if (!isMale) continue;
                int score = 1;
                if (!v.isNetworkConnectionRequired()) score += 4;
                if ("US".equalsIgnoreCase(v.getLocale().getCountry())) score += 2;
                if (v.getQuality() >= Voice.QUALITY_HIGH) score += 1;
                if (score > bestScore) {
                    bestScore = score;
                    best = v;
                }
            }
            if (best != null) {
                tts.setVoice(best);
            }
        } catch (Exception ignored) {
        }
    }

    private boolean isLocalPiHost(String host) {
        if (host == null || host.isEmpty()) return false;
        String h = host.toLowerCase(Locale.US);
        if (h.equals(MDNS_HOST) || h.equals("orangepizero3w") || h.equals("localhost") || h.equals("127.0.0.1")) {
            return true;
        }
        if (h.startsWith("192.168.") || h.startsWith("10.")) {
            return true;
        }
        if (h.startsWith("172.")) {
            String[] parts = h.split("\\.");
            if (parts.length == 4) {
                try {
                    int second = Integer.parseInt(parts[1]);
                    return second >= 16 && second <= 31;
                } catch (NumberFormatException ignored) {
                }
            }
        }
        return false;
    }

    private void requestAppPermissions() {
        List<String> needed = new ArrayList<>();
        String[] base = new String[] {
                Manifest.permission.RECORD_AUDIO,
                Manifest.permission.ACCESS_FINE_LOCATION
        };
        for (String p : base) {
            if (checkSelfPermission(p) != PackageManager.PERMISSION_GRANTED) {
                needed.add(p);
            }
        }
        if (Build.VERSION.SDK_INT >= 31) {
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.BLUETOOTH_SCAN);
            }
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.BLUETOOTH_CONNECT);
            }
        }
        if (!needed.isEmpty()) {
            requestPermissions(needed.toArray(new String[0]), REQ_PERMS);
        }
    }

    private boolean hasBlePermissions() {
        if (Build.VERSION.SDK_INT >= 31) {
            return checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN) == PackageManager.PERMISSION_GRANTED
                    && checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED;
        }
        return checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    private boolean isPortOpen(String host, int port, int timeoutMs) {
        if (host == null || host.trim().isEmpty()) return false;
        try (Socket s = new Socket()) {
            s.connect(new InetSocketAddress(host.trim(), port), timeoutMs);
            return true;
        } catch (Exception ignored) {
            return false;
        }
    }

    private String udpDiscoverHost() {
        try (DatagramSocket sock = new DatagramSocket()) {
            sock.setBroadcast(true);
            sock.setSoTimeout(1200);
            byte[] req = "CAR_AGENT_DISCOVER".getBytes(StandardCharsets.UTF_8);
            DatagramPacket out = new DatagramPacket(
                    req, req.length, InetAddress.getByName("255.255.255.255"), DISCOVER_PORT
            );
            sock.send(out);
            byte[] buf = new byte[1024];
            DatagramPacket in = new DatagramPacket(buf, buf.length);
            sock.receive(in);
            String body = new String(in.getData(), 0, in.getLength(), StandardCharsets.UTF_8);
            JSONObject obj = new JSONObject(body);
            String ip = obj.optString("ip", "").trim();
            if (!ip.isEmpty()) return ip;
            return in.getAddress().getHostAddress();
        } catch (Exception ignored) {
            return null;
        }
    }

    private String getOfflineUrl() {
        File cached = new File(getFilesDir(), "phone_cached.html");
        if (cached.exists() && cached.length() > 1000) {
            return "file://" + cached.getAbsolutePath();
        }
        return OFFLINE_URL;
    }

    private void cacheOfflinePhoneUi(String host) {
        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                conn = (HttpURLConnection) new URL("http://" + host + ":" + HTTP_PORT + "/phone").openConnection();
                conn.setConnectTimeout(2500);
                conn.setReadTimeout(5000);
                if (conn.getResponseCode() != 200) return;
                ByteArrayOutputStream bos = new ByteArrayOutputStream();
                byte[] buf = new byte[8192];
                try (InputStream is = conn.getInputStream()) {
                    int n;
                    while ((n = is.read(buf)) > 0) bos.write(buf, 0, n);
                }
                byte[] data = bos.toByteArray();
                String check = new String(data, Math.max(0, data.length - 256), Math.min(256, data.length), StandardCharsets.UTF_8);
                if (data.length > 5000 && check.toLowerCase(Locale.US).contains("</html>")) {
                    File tmp = new File(getFilesDir(), "phone_cached.html.tmp");
                    try (FileOutputStream fos = new FileOutputStream(tmp)) {
                        fos.write(data);
                    }
                    File dst = new File(getFilesDir(), "phone_cached.html");
                    tmp.renameTo(dst);
                }
            } catch (Exception ignored) {
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "ui-cache").start();
    }

    private void emitUpdateState(String state, String msg) {
        String js = "window.onNativeUpdateState&&window.onNativeUpdateState("
                + JSONObject.quote(state) + "," + JSONObject.quote(msg) + ");";
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript(js, null);
        });
    }

    private void startAppUpdateInternal() {
        if (!getPackageManager().canRequestPackageInstalls()) {
            emitUpdateState("permission", "Allow 'Install unknown apps' for Bee Car, then tap Update App again.");
            try {
                Intent i = new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + getPackageName()));
                i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                startActivity(i);
            } catch (Exception e) {
                emitUpdateState("error", "Open Settings > Install unknown apps for Bee Car.");
            }
            return;
        }
        final String host = (currentHost != null && !currentHost.isEmpty()) ? currentHost : DEFAULT_PI_HOST;
        emitUpdateState("downloading", "Downloading update...");
        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                conn = (HttpURLConnection) new URL("http://" + host + ":" + HTTP_PORT + "/download/BeeCar.apk").openConnection();
                conn.setConnectTimeout(4000);
                conn.setReadTimeout(15000);
                int code = conn.getResponseCode();
                if (code != 200) {
                    emitUpdateState("error", "Server returned HTTP " + code);
                    return;
                }
                int total = conn.getContentLength();
                File apk = new File(getCacheDir(), ApkProvider.APK_NAME);
                byte[] buf = new byte[8192];
                int readTotal = 0;
                int lastPct = -1;
                try (InputStream is = conn.getInputStream(); FileOutputStream fos = new FileOutputStream(apk)) {
                    int n;
                    while ((n = is.read(buf)) > 0) {
                        fos.write(buf, 0, n);
                        readTotal += n;
                        if (total > 0) {
                            int pct = Math.min(100, (int) ((readTotal * 100L) / total));
                            if (pct != lastPct && (pct % 10 == 0 || pct == 100)) {
                                lastPct = pct;
                                emitUpdateState("downloading", "Downloading " + pct + "%...");
                            }
                        }
                    }
                }
                if (apk.length() < 10240) {
                    emitUpdateState("error", "Downloaded APK looks incomplete.");
                    return;
                }
                try (InputStream chk = new java.io.FileInputStream(apk)) {
                    byte[] hdr = new byte[4];
                    if (chk.read(hdr) != 4 || hdr[0] != 0x50 || hdr[1] != 0x4B || hdr[2] != 0x03 || hdr[3] != 0x04) {
                        emitUpdateState("error", "Invalid APK file received.");
                        return;
                    }
                }
                mainHandler.post(() -> {
                    try {
                        Intent intent = new Intent(Intent.ACTION_VIEW);
                        Uri uri = Uri.parse("content://" + ApkProvider.AUTHORITY + "/" + ApkProvider.APK_NAME);
                        intent.setDataAndType(uri, "application/vnd.android.package-archive");
                        intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
                        startActivity(intent);
                        emitUpdateState("ready", "Tap Update to finish installing.");
                    } catch (Exception e) {
                        emitUpdateState("error", "Installer error: " + e.getMessage());
                    }
                });
            } catch (Exception e) {
                emitUpdateState("error", "Connect to Pi Wi-Fi to update.");
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "apk-update").start();
    }

    private void discoverAndLoad() {
        new Thread(() -> {
            String found = null;
            // Fast path: check saved IP first (~15 ms on home Wi-Fi)
            String saved = prefs.getString(KEY_PI_HOST, DEFAULT_PI_HOST);
            if (isPortOpen(saved, HTTPS_PORT, 500)) {
                found = saved;
            }
            if (found == null) {
                String udpIp = udpDiscoverHost();
                if (udpIp != null && isPortOpen(udpIp, HTTPS_PORT, 1000)) {
                    found = udpIp;
                }
            }
            if (found == null) {
                try {
                    InetAddress addr = InetAddress.getByName(MDNS_HOST);
                    if (addr != null && isPortOpen(MDNS_HOST, HTTPS_PORT, 1000)) {
                        found = MDNS_HOST;
                    }
                } catch (Exception ignored) {
                }
            }

            final String finalHost = found;
            mainHandler.post(() -> {
                if (!"wifi".equals(connMode)) return;
                if (finalHost != null) {
                    offlineFallbackShown = false;
                    currentHost = finalHost;
                    prefs.edit().putString(KEY_PI_HOST, finalHost).apply();
                    webView.loadUrl("https://" + finalHost + ":" + HTTPS_PORT + "/phone");
                    cacheOfflinePhoneUi(finalHost);
                } else {
                    offlineFallbackShown = true;
                    webView.loadUrl(getOfflineUrl());
                }
            });
        }, "pi-discover").start();
    }

    private void emitBleState(String state, String msg) {
        String js = "window.onNativeBleState&&window.onNativeBleState("
                + JSONObject.quote(state) + "," + JSONObject.quote(msg) + ");";
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript(js, null);
        });
    }

    private void emitBleStatus(byte[] value) {
        if (value == null || value.length == 0) return;
        String json = new String(value, StandardCharsets.UTF_8);
        String js = "window.onNativeBleStatus&&window.onNativeBleStatus(" + JSONObject.quote(json) + ");";
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript(js, null);
        });
    }

    private void emitMicState(boolean active, float peak, String msg) {
        String js = "window.onNativeMicState&&window.onNativeMicState("
                + active + "," + String.format(Locale.US, "%.3f", peak) + "," + JSONObject.quote(msg != null ? msg : "") + ");";
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript(js, null);
        });
    }

    private void emitVoiceText(String text) {
        String js = "window.onNativeVoiceText&&window.onNativeVoiceText(" + JSONObject.quote(text) + ");";
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript(js, null);
        });
    }

    // ------------------------------------------------------------------ //
    // Native Wi-Fi 16 kHz PCM Mic Streamer & Offline BLE SpeechRecognizer
    // ------------------------------------------------------------------ //

    @SuppressLint("MissingPermission")
    private boolean startWifiMicInternal() {
        stopMicInternal();
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQ_PERMS);
            emitMicState(false, 0f, "Allow Microphone permission and tap Mic again.");
            return false;
        }
        final int sampleRate = 16000;
        final int chunkBytes = 3200; // 100 ms mono 16-bit PCM
        final int minBuf = AudioRecord.getMinBufferSize(
                sampleRate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
        );
        if (minBuf <= 0) {
            emitMicState(false, 0f, "Microphone buffer unavailable.");
            return false;
        }
        final int bufSize = Math.max(minBuf * 2, chunkBytes * 2);
        try {
            audioRecord = new AudioRecord(
                    MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                    sampleRate,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    bufSize
            );
            if (audioRecord.getState() != AudioRecord.STATE_INITIALIZED) {
                audioRecord.release();
                audioRecord = null;
                emitMicState(false, 0f, "Could not initialize phone microphone.");
                return false;
            }
            audioRecord.startRecording();
        } catch (Exception e) {
            if (audioRecord != null) {
                try { audioRecord.release(); } catch (Exception ignored) {}
                audioRecord = null;
            }
            emitMicState(false, 0f, "Mic error: " + e.getMessage());
            return false;
        }

        micRunning = true;
        emitMicState(true, 0f, "Streaming live mic over Wi-Fi...");
        final String host = (currentHost != null && !currentHost.isEmpty()) ? currentHost : DEFAULT_PI_HOST;
        final String endpoint = "http://" + host + ":" + HTTP_PORT + "/audio/mic";

        micThread = new Thread(() -> {
            byte[] buf = new byte[chunkBytes];
            long lastEmit = 0;
            while (micRunning && audioRecord != null) {
                int read = 0;
                try {
                    read = audioRecord.read(buf, 0, buf.length);
                } catch (Exception ignored) {
                    break;
                }
                if (read <= 0) continue;

                int maxAbs = 0;
                for (int i = 0; i + 1 < read; i += 4) {
                    short s = (short) ((buf[i] & 0xFF) | (buf[i + 1] << 8));
                    int a = Math.abs((int) s);
                    if (a > maxAbs) maxAbs = a;
                }
                float peak = Math.min(1f, maxAbs / 32768f);
                long now = System.currentTimeMillis();
                if (now - lastEmit >= 200) {
                    lastEmit = now;
                    emitMicState(true, peak, "");
                }

                HttpURLConnection conn = null;
                try {
                    conn = (HttpURLConnection) new URL(endpoint).openConnection();
                    conn.setRequestMethod("POST");
                    conn.setConnectTimeout(2000);
                    conn.setReadTimeout(3000);
                    conn.setDoOutput(true);
                    conn.setFixedLengthStreamingMode(read);
                    conn.setRequestProperty("Content-Type", "application/octet-stream");
                    try (OutputStream os = conn.getOutputStream()) {
                        os.write(buf, 0, read);
                        os.flush();
                    }
                    conn.getResponseCode();
                } catch (Exception e) {
                    if (now - lastEmit >= 180) {
                        emitMicState(true, -1f, "Mic packet failed (check Wi-Fi).");
                    }
                } finally {
                    if (conn != null) conn.disconnect();
                }
            }
            releaseAudioRecord();
            emitMicState(false, 0f, "");
        }, "bee-wifi-mic");
        micThread.start();
        return true;
    }

    private void releaseAudioRecord() {
        AudioRecord ar = audioRecord;
        audioRecord = null;
        if (ar != null) {
            try { ar.stop(); } catch (Exception ignored) {}
            try { ar.release(); } catch (Exception ignored) {}
        }
    }

    private void startBleVoiceInternal() {
        stopMicInternal();
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQ_PERMS);
            emitMicState(false, 0f, "Allow Microphone permission and tap Mic again.");
            return;
        }
        if (!SpeechRecognizer.isRecognitionAvailable(this)) {
            emitMicState(false, 0f, "Speech recognition not available on this phone.");
            return;
        }
        try {
            speechRecognizer = SpeechRecognizer.createSpeechRecognizer(this);
            speechRecognizer.setRecognitionListener(new RecognitionListener() {
                @Override public void onReadyForSpeech(Bundle params) {
                    voiceListening = true;
                    emitMicState(true, 0.35f, "Listening...");
                }
                @Override public void onBeginningOfSpeech() {
                    emitMicState(true, 0.65f, "Listening...");
                }
                @Override public void onRmsChanged(float rmsdB) {}
                @Override public void onBufferReceived(byte[] buffer) {}
                @Override public void onEndOfSpeech() {
                    emitMicState(true, 0.1f, "Processing...");
                }
                @Override public void onError(int error) {
                    voiceListening = false;
                    destroySpeechRecognizer();
                    emitMicState(false, 0f, error == SpeechRecognizer.ERROR_NO_MATCH ? "Didn't catch that." : "");
                }
                @Override public void onResults(Bundle results) {
                    voiceListening = false;
                    ArrayList<String> list = results != null
                            ? results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                            : null;
                    destroySpeechRecognizer();
                    emitMicState(false, 0f, "");
                    if (list != null && !list.isEmpty()) {
                        String text = list.get(0).trim();
                        if (!text.isEmpty()) emitVoiceText(text);
                    }
                }
                @Override public void onPartialResults(Bundle partialResults) {}
                @Override public void onEvent(int eventType, Bundle params) {}
            });
            Intent intent = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.US.toLanguageTag());
            intent.putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true);
            intent.putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1);
            voiceListening = true;
            speechRecognizer.startListening(intent);
        } catch (Exception e) {
            voiceListening = false;
            destroySpeechRecognizer();
            emitMicState(false, 0f, "Voice error: " + e.getMessage());
        }
    }

    private void destroySpeechRecognizer() {
        if (speechRecognizer != null) {
            try { speechRecognizer.destroy(); } catch (Exception ignored) {}
            speechRecognizer = null;
        }
    }

    private void stopMicInternal() {
        micRunning = false;
        releaseAudioRecord();
        if (micThread != null) {
            micThread = null;
        }
        if (voiceListening || speechRecognizer != null) {
            voiceListening = false;
            try {
                if (speechRecognizer != null) speechRecognizer.cancel();
            } catch (Exception ignored) {}
            destroySpeechRecognizer();
        }
        emitMicState(false, 0f, "");
    }

    // ------------------------------------------------------------------ //
    // BLE GATT
    // ------------------------------------------------------------------ //

    @SuppressLint("MissingPermission")
    private void stopBleScan() {
        if (scanTimeoutTask != null) {
            mainHandler.removeCallbacks(scanTimeoutTask);
            scanTimeoutTask = null;
        }
        if (fallbackScanTask != null) {
            mainHandler.removeCallbacks(fallbackScanTask);
            fallbackScanTask = null;
        }
        if (scanning && activeScanner != null && activeScanCb != null) {
            try { activeScanner.stopScan(activeScanCb); } catch (Exception ignored) {}
        }
        scanning = false;
        activeScanCb = null;
    }

    @SuppressLint("MissingPermission")
    private void startBleConnect() {
        if (!hasBlePermissions()) {
            requestAppPermissions();
            emitBleState("error", "Allow Bluetooth permission and tap Connect BT again.");
            return;
        }
        BluetoothManager bm = (BluetoothManager) getSystemService(Context.BLUETOOTH_SERVICE);
        BluetoothAdapter adapter = bm != null ? bm.getAdapter() : null;
        if (adapter == null || !adapter.isEnabled()) {
            emitBleState("error", "Turn on Bluetooth on your phone first.");
            return;
        }
        BluetoothLeScanner scanner = adapter.getBluetoothLeScanner();
        if (scanner == null) {
            emitBleState("error", "Bluetooth scanner unavailable.");
            return;
        }

        closeGatt();
        stopBleScan();
        activeScanner = scanner;
        scanning = true;
        emitBleState("connecting", "Searching for Bee-Car...");

        activeScanCb = new ScanCallback() {
            @Override
            public void onScanResult(int callbackType, ScanResult result) {
                BluetoothDevice dev = result.getDevice();
                if (dev == null) return;
                String name = dev.getName();
                boolean hasSvc = result.getScanRecord() != null
                        && result.getScanRecord().getServiceUuids() != null
                        && result.getScanRecord().getServiceUuids().contains(new ParcelUuid(BEE_SVC_UUID));
                if (hasSvc || (name != null && name.startsWith("Bee"))) {
                    stopBleScan();
                    emitBleState("connecting", "Connecting to " + (name != null ? name : "Bee-Car") + "...");
                    notificationsEnabled = false;
                    gatt = dev.connectGatt(MainActivity.this, false, gattCallback, BluetoothDevice.TRANSPORT_LE);
                }
            }

            @Override
            public void onScanFailed(int errorCode) {
                stopBleScan();
                emitBleState("error", "Bluetooth scan failed (" + errorCode + ").");
            }
        };

        ScanSettings settings = new ScanSettings.Builder()
                .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
                .build();
        ScanFilter filter = new ScanFilter.Builder()
                .setServiceUuid(new ParcelUuid(BEE_SVC_UUID))
                .build();
        try {
            scanner.startScan(Collections.singletonList(filter), settings, activeScanCb);
        } catch (Exception e) {
            stopBleScan();
            emitBleState("error", "Scan error: " + e.getMessage());
            return;
        }

        fallbackScanTask = () -> {
            if (!scanning || activeScanner == null || activeScanCb == null) return;
            try {
                activeScanner.stopScan(activeScanCb);
                activeScanner.startScan(null, settings, activeScanCb);
            } catch (Exception ignored) {
            }
        };
        mainHandler.postDelayed(fallbackScanTask, 3500);

        scanTimeoutTask = () -> {
            if (!scanning) return;
            stopBleScan();
            emitBleState("disconnected", "Bee-Car not found. Make sure the Pi is powered on.");
        };
        mainHandler.postDelayed(scanTimeoutTask, 12000);
    }

    @SuppressLint("MissingPermission")
    private void enableStatusNotifications(BluetoothGatt g) {
        if (notificationsEnabled || stChar == null) return;
        notificationsEnabled = true;
        g.setCharacteristicNotification(stChar, true);
        BluetoothGattDescriptor desc = stChar.getDescriptor(CCCD_UUID);
        if (desc == null) {
            g.readCharacteristic(stChar);
            bleConnected = true;
            emitBleState("connected", "Connected to Bee-Car via Bluetooth!");
            return;
        }
        byte[] val = BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE;
        if (Build.VERSION.SDK_INT >= 33) {
            g.writeDescriptor(desc, val);
        } else {
            writeDescriptorLegacy(g, desc, val);
        }
    }

    @SuppressWarnings("deprecation")
    @SuppressLint("MissingPermission")
    private void writeDescriptorLegacy(BluetoothGatt g, BluetoothGattDescriptor desc, byte[] val) {
        desc.setValue(val);
        g.writeDescriptor(desc);
    }

    @SuppressWarnings("deprecation")
    @SuppressLint("MissingPermission")
    private boolean writeCmdLegacy(BluetoothGatt g, BluetoothGattCharacteristic ch, byte[] bytes) {
        ch.setWriteType(BluetoothGattCharacteristic.WRITE_TYPE_NO_RESPONSE);
        ch.setValue(bytes);
        return g.writeCharacteristic(ch);
    }

    private final BluetoothGattCallback gattCallback = new BluetoothGattCallback() {
        @SuppressLint("MissingPermission")
        @Override
        public void onConnectionStateChange(BluetoothGatt g, int status, int newState) {
            if (newState == BluetoothProfile.STATE_CONNECTED) {
                emitBleState("connecting", "Discovering Bee-Car service...");
                g.discoverServices();
            } else if (newState == BluetoothProfile.STATE_DISCONNECTED) {
                boolean wasConnected = bleConnected;
                bleConnected = false;
                cmdChar = null;
                stChar = null;
                notificationsEnabled = false;
                try { g.close(); } catch (Exception ignored) {}
                if (gatt == g) gatt = null;
                if (!wasConnected && "bt".equals(connMode) && bleRetries < 2) {
                    bleRetries++;
                    emitBleState("connecting", "Reconnecting to Bee-Car (" + bleRetries + "/2)...");
                    mainHandler.postDelayed(() -> {
                        if ("bt".equals(connMode) && !bleConnected && !scanning) {
                            startBleConnect();
                        }
                    }, 900);
                    return;
                }
                bleRetries = 0;
                emitBleState("disconnected", "Disconnected from Bee-Car.");
            }
        }

        @SuppressLint("MissingPermission")
        @Override
        public void onServicesDiscovered(BluetoothGatt g, int status) {
            if (status != BluetoothGatt.GATT_SUCCESS) {
                emitBleState("error", "Service discovery failed.");
                return;
            }
            BluetoothGattService svc = g.getService(BEE_SVC_UUID);
            if (svc == null) {
                emitBleState("error", "Bee-Car BLE service not found.");
                return;
            }
            cmdChar = svc.getCharacteristic(BEE_CMD_UUID);
            stChar = svc.getCharacteristic(BEE_ST_UUID);
            if (cmdChar == null || stChar == null) {
                emitBleState("error", "Bee-Car BLE characteristics missing.");
                return;
            }
            boolean mtuRequested = false;
            try { mtuRequested = g.requestMtu(247); } catch (Exception ignored) {}
            if (!mtuRequested) enableStatusNotifications(g);
        }

        @Override
        public void onMtuChanged(BluetoothGatt g, int mtu, int status) {
            enableStatusNotifications(g);
        }

        @SuppressLint("MissingPermission")
        @Override
        public void onDescriptorWrite(BluetoothGatt g, BluetoothGattDescriptor descriptor, int status) {
            bleRetries = 0;
            bleConnected = true;
            emitBleState("connected", "Connected to Bee-Car via Bluetooth! Works with Wi-Fi off.");
            if (stChar != null) {
                try { g.readCharacteristic(stChar); } catch (Exception ignored) {}
            }
        }

        @Override
        public void onCharacteristicChanged(BluetoothGatt g, BluetoothGattCharacteristic characteristic, byte[] value) {
            if (BEE_ST_UUID.equals(characteristic.getUuid())) emitBleStatus(value);
        }

        @SuppressWarnings("deprecation")
        @Override
        public void onCharacteristicChanged(BluetoothGatt g, BluetoothGattCharacteristic characteristic) {
            if (Build.VERSION.SDK_INT < 33 && BEE_ST_UUID.equals(characteristic.getUuid())) {
                emitBleStatus(characteristic.getValue());
            }
        }

        @Override
        public void onCharacteristicRead(BluetoothGatt g, BluetoothGattCharacteristic characteristic, byte[] value, int status) {
            if (status == BluetoothGatt.GATT_SUCCESS && BEE_ST_UUID.equals(characteristic.getUuid())) {
                emitBleStatus(value);
            }
        }

        @SuppressWarnings("deprecation")
        @Override
        public void onCharacteristicRead(BluetoothGatt g, BluetoothGattCharacteristic characteristic, int status) {
            if (Build.VERSION.SDK_INT < 33 && status == BluetoothGatt.GATT_SUCCESS && BEE_ST_UUID.equals(characteristic.getUuid())) {
                emitBleStatus(characteristic.getValue());
            }
        }
    };

    @SuppressLint("MissingPermission")
    private void closeGatt() {
        bleConnected = false;
        cmdChar = null;
        stChar = null;
        notificationsEnabled = false;
        if (gatt != null) {
            try { gatt.disconnect(); } catch (Exception ignored) {}
            try { gatt.close(); } catch (Exception ignored) {}
            gatt = null;
        }
    }

    public class BleBridge {
        @JavascriptInterface
        public boolean isAvailable() {
            return true;
        }

        @JavascriptInterface
        public String getPiHost() {
            return currentHost != null ? currentHost : DEFAULT_PI_HOST;
        }

        @JavascriptInterface
        public void rediscoverPi() {
            mainHandler.post(() -> discoverAndLoad());
        }

        @JavascriptInterface
        public void setPiHost(String host) {
            if (host == null) return;
            String clean = host.trim();
            if (clean.isEmpty()) return;
            currentHost = clean;
            prefs.edit().putString(KEY_PI_HOST, clean).apply();
            mainHandler.post(() -> {
                offlineFallbackShown = false;
                webView.loadUrl("https://" + clean + ":" + HTTPS_PORT + "/phone");
            });
        }

        @JavascriptInterface
        public String getConnMode() {
            return connMode;
        }

        @JavascriptInterface
        public void setConnMode(String mode) {
            final String next = "bt".equalsIgnoreCase(mode) ? "bt" : "wifi";
            connMode = next;
            prefs.edit().putString(KEY_CONN_MODE, next).apply();
            mainHandler.post(() -> {
                if ("bt".equals(next)) {
                    bleRetries = 0;
                    startBleConnect();
                } else {
                    bleRetries = 0;
                    stopBleScan();
                    closeGatt();
                    emitBleState("disconnected", "Switched to Wi-Fi mode.");
                    String url = webView != null ? webView.getUrl() : null;
                    if (url == null || !url.startsWith("https://")) {
                        discoverAndLoad();
                    }
                }
            });
        }

        @JavascriptInterface
        public void connectWifi() {
            connMode = "wifi";
            prefs.edit().putString(KEY_CONN_MODE, "wifi").apply();
            mainHandler.post(() -> {
                bleRetries = 0;
                stopBleScan();
                closeGatt();
                discoverAndLoad();
            });
        }

        @JavascriptInterface
        public void connect() {
            bleRetries = 0;
            mainHandler.post(() -> startBleConnect());
        }

        @JavascriptInterface
        public void disconnect() {
            mainHandler.post(() -> {
                stopBleScan();
                closeGatt();
                emitBleState("disconnected", "Disconnected from Bee-Car.");
            });
        }

        @SuppressLint("MissingPermission")
        @JavascriptInterface
        public boolean send(String json) {
            if (!bleConnected || gatt == null || cmdChar == null || json == null) return false;
            try {
                byte[] bytes = json.getBytes(StandardCharsets.UTF_8);
                if (Build.VERSION.SDK_INT >= 33) {
                    int rc = gatt.writeCharacteristic(cmdChar, bytes, BluetoothGattCharacteristic.WRITE_TYPE_NO_RESPONSE);
                    return rc == android.bluetooth.BluetoothStatusCodes.SUCCESS;
                }
                return writeCmdLegacy(gatt, cmdChar, bytes);
            } catch (Exception ignored) {
                return false;
            }
        }

        @JavascriptInterface
        public void speak(String text) {
            if (text == null || text.trim().isEmpty()) return;
            mainHandler.post(() -> {
                if (tts != null && ttsReady) {
                    tts.speak(text.trim(), TextToSpeech.QUEUE_FLUSH, null, "bee-" + System.currentTimeMillis());
                }
            });
        }

        @JavascriptInterface
        public void stopSpeaking() {
            mainHandler.post(() -> {
                if (tts != null) {
                    try { tts.stop(); } catch (Exception ignored) {}
                }
            });
        }

        @JavascriptInterface
        public boolean startWifiMic() {
            mainHandler.post(() -> startWifiMicInternal());
            return true;
        }

        @JavascriptInterface
        public void startBleVoice() {
            mainHandler.post(() -> startBleVoiceInternal());
        }

        @JavascriptInterface
        public void stopMic() {
            mainHandler.post(() -> stopMicInternal());
        }

        @JavascriptInterface
        public int getAppVersionCode() {
            try {
                PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
                if (Build.VERSION.SDK_INT >= 28) {
                    return (int) info.getLongVersionCode();
                }
                return getLegacyVersionCode(info);
            } catch (Exception ignored) {
                return 0;
            }
        }

        @JavascriptInterface
        public String getAppVersionName() {
            try {
                PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
                return info.versionName != null ? info.versionName : "1.0";
            } catch (Exception ignored) {
                return "1.0";
            }
        }

        @JavascriptInterface
        public void updateApp() {
            mainHandler.post(() -> startAppUpdateInternal());
        }
    }

    @SuppressWarnings("deprecation")
    private int getLegacyVersionCode(PackageInfo info) {
        return info.versionCode;
    }

    @SuppressWarnings("deprecation")
    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        stopMicInternal();
        stopBleScan();
        closeGatt();
        if (tts != null) {
            try { tts.stop(); } catch (Exception ignored) {}
            try { tts.shutdown(); } catch (Exception ignored) {}
            tts = null;
        }
        if (webView != null) {
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
