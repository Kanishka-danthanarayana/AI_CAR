package com.bee.car;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.net.Uri;
import android.net.http.SslError;
import android.net.wifi.WifiNetworkSpecifier;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.Process;
import android.provider.Settings;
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
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Enumeration;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;

/**
 * Bee AI Car Android client (Zero-Bluetooth, Direct Car Wi-Fi architecture).
 *
 * Joins the Orange Pi's own always-on WPA2 hotspot (`Bee-Car-WiFi` @ 10.42.0.1) via
 * Android's WifiNetworkSpecifier API (keeping mobile data alive on Android 10+).
 * Home Wi-Fi discovery is also supported as a secondary fallback.
 */
public class MainActivity extends Activity {
    private static final String PREFS_NAME = "bee_car_prefs";
    private static final String KEY_PI_HOST = "pi_host";
    private static final String BEE_AP_SSID = "Bee-Car-WiFi";
    private static final String BEE_AP_PASS = "beecar1234";
    private static final String BEE_AP_IP = "10.42.0.1";
    private static final String DEFAULT_PI_HOST = "192.168.8.38";
    private static final String MDNS_HOST = "orangepizero3w.local";
    private static final int DISCOVER_PORT = 8766;
    private static final int HTTP_PORT = 8080;
    private static final String OFFLINE_URL = "file:///android_asset/phone.html";
    private static final int REQ_PERMS = 1001;

    private WebView webView;
    private SharedPreferences prefs;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private volatile String currentHost = BEE_AP_IP;
    private volatile boolean offlineFallbackShown = false;
    private volatile boolean destroyed = false;

    // Active direct Car Wi-Fi network requested via WifiNetworkSpecifier
    private volatile Network beeApNetwork = null;
    private ConnectivityManager.NetworkCallback beeApCallback = null;

    // Native Android GPS listener (works over plain HTTP without HTTPS geolocation requirement)
    private LocationManager locationManager;
    private LocationListener gpsListener;

    // Native 16 kHz wideband mic streamer routed directly over the active Car Wi-Fi network
    private volatile boolean micRunning = false;
    private Thread micCaptureThread;
    private Thread micSenderThread;
    private volatile ArrayBlockingQueue<byte[]> micQueue;
    private volatile boolean ttsPlaying = false;
    private volatile long ttsMuteUntil = 0L;
    private AudioRecord audioRecord;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        int bg = Color.parseColor("#0B0D11");
        getWindow().getDecorView().setBackgroundColor(bg);
        getWindow().setStatusBarColor(bg);
        getWindow().setNavigationBarColor(bg);

        prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        currentHost = prefs.getString(KEY_PI_HOST, BEE_AP_IP);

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

        NativeBridge bridge = new NativeBridge();
        webView.addJavascriptInterface(bridge, "BeeNativeBle");
        webView.addJavascriptInterface(bridge, "BeeNative");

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
                    if (!granted.isEmpty()) request.grant(granted.toArray(new String[0]));
                    else request.deny();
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
                try { host = Uri.parse(url).getHost(); } catch (Exception ignored) {}
                if (isLocalPiHost(host)) handler.proceed();
                else handler.cancel();
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request != null && request.isForMainFrame() && !offlineFallbackShown) {
                    offlineFallbackShown = true;
                    view.loadUrl(getOfflineUrl());
                    emitConnectState("idle", "Make sure Bee is powered on, then tap Connect to Bee.");
                }
            }
        });

        setContentView(webView);
        requestAppPermissions();

        // Show the clean "Connect to Bee" landing screen immediately, and auto-enter if already on 10.42.0.1.
        offlineFallbackShown = true;
        webView.loadUrl(getOfflineUrl());
        probeAlreadyOnCarAp();
    }

    private void requestAppPermissions() {
        List<String> needed = new ArrayList<>();
        for (String p : new String[]{Manifest.permission.RECORD_AUDIO, Manifest.permission.ACCESS_FINE_LOCATION}) {
            if (checkSelfPermission(p) != PackageManager.PERMISSION_GRANTED) needed.add(p);
        }
        if (!needed.isEmpty()) requestPermissions(needed.toArray(new String[0]), REQ_PERMS);
    }

    private Network findWifiNetwork() {
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm == null) return null;
            for (Network n : cm.getAllNetworks()) {
                NetworkCapabilities caps = cm.getNetworkCapabilities(n);
                if (caps != null && caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)) {
                    return n;
                }
            }
        } catch (Exception ignored) {}
        return null;
    }

    private Network activeHttpNetwork() {
        Network ap = beeApNetwork;
        if (ap != null) return ap;
        return findWifiNetwork();
    }

    private String activeHttpOrigin() {
        String host = (currentHost != null && !currentHost.isEmpty()) ? currentHost : BEE_AP_IP;
        return "http://" + host + ":" + HTTP_PORT;
    }

    private void bindProcessNetwork(Network net) {
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm != null) cm.bindProcessToNetwork(net);
        } catch (Exception ignored) {}
    }

    private void releaseBeeApCallback() {
        if (beeApCallback == null) return;
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm != null) cm.unregisterNetworkCallback(beeApCallback);
        } catch (Exception ignored) {}
        beeApCallback = null;
        beeApNetwork = null;
    }

    private void emitConnectState(String state, String msg) {
        String js = "window.onNativeConnectState&&window.onNativeConnectState("
                + JSONObject.quote(state) + "," + JSONObject.quote(msg != null ? msg : "") + ");";
        mainHandler.post(() -> {
            if (webView != null && !destroyed) webView.evaluateJavascript(js, null);
        });
    }

    private void emitWifiState(String state, String msg) {
        String js = "window.onNativeWifiState&&window.onNativeWifiState("
                + JSONObject.quote(state) + "," + JSONObject.quote(msg != null ? msg : "") + ");";
        mainHandler.post(() -> {
            if (webView != null && !destroyed) webView.evaluateJavascript(js, null);
        });
    }

    private boolean isPiHttpAlive(String host, Network net, int timeoutMs) {
        if (host == null || host.trim().isEmpty()) return false;
        HttpURLConnection conn = null;
        try {
            URL url = new URL("http://" + host.trim() + ":" + HTTP_PORT + "/api/status");
            conn = (net != null) ? (HttpURLConnection) net.openConnection(url)
                    : (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(timeoutMs);
            conn.setReadTimeout(timeoutMs);
            conn.setRequestMethod("GET");
            return conn.getResponseCode() == 200;
        } catch (Exception ignored) {
            return false;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private boolean isLocalPiHost(String host) {
        if (host == null || host.isEmpty()) return false;
        String h = host.toLowerCase(Locale.US);
        if (h.equals(MDNS_HOST) || h.equals("orangepizero3w") || h.equals("bee.car")
                || h.equals("localhost") || h.equals("127.0.0.1")) return true;
        if (h.startsWith("192.168.") || h.startsWith("10.")) return true;
        if (h.startsWith("172.")) {
            String[] parts = h.split("\\.");
            if (parts.length == 4) {
                try {
                    int second = Integer.parseInt(parts[1]);
                    return second >= 16 && second <= 31;
                } catch (NumberFormatException ignored) {}
            }
        }
        return false;
    }

    private String getOfflineUrl() {
        File cached = new File(getFilesDir(), "phone_cached.html");
        if (cached.exists() && cached.length() > 1000) return "file://" + cached.getAbsolutePath();
        return OFFLINE_URL;
    }

    private void cacheOfflinePhoneUi(String host, Network net) {
        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                URL url = new URL("http://" + host + ":" + HTTP_PORT + "/phone");
                conn = (net != null) ? (HttpURLConnection) net.openConnection(url)
                        : (HttpURLConnection) url.openConnection();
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
                    try (FileOutputStream fos = new FileOutputStream(tmp)) { fos.write(data); }
                    tmp.renameTo(new File(getFilesDir(), "phone_cached.html"));
                }
            } catch (Exception ignored) {
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "ui-cache").start();
    }

    private void loadCarUi(String host, Network net) {
        if (destroyed || webView == null) return;
        if (net != null) bindProcessNetwork(net);
        offlineFallbackShown = false;
        currentHost = host;
        prefs.edit().putString(KEY_PI_HOST, host).apply();
        emitConnectState("connected", "Connected to " + (BEE_AP_IP.equals(host) ? BEE_AP_SSID : host) + "!");
        emitWifiState("connected", "Connected to " + host + ".");
        webView.loadUrl("http://" + host + ":" + HTTP_PORT + "/phone?t=" + System.currentTimeMillis());
        cacheOfflinePhoneUi(host, net);
    }

    private void probeAlreadyOnCarAp() {
        new Thread(() -> {
            Network wifiNet = findWifiNetwork();
            if (isPiHttpAlive(BEE_AP_IP, wifiNet, 1200)) {
                final Network net = wifiNet;
                mainHandler.post(() -> {
                    if (!destroyed && offlineFallbackShown) loadCarUi(BEE_AP_IP, net);
                });
            }
        }, "ap-probe").start();
    }

    // ------------------------------------------------------------------ //
    // Direct Car Wi-Fi Hotspot Connection (WifiNetworkSpecifier)
    // ------------------------------------------------------------------ //

    private void connectToBeeInternal() {
        stopMicInternal();
        emitConnectState("connecting", "Checking for " + BEE_AP_SSID + "...");

        new Thread(() -> {
            Network existingWifi = findWifiNetwork();
            if (isPiHttpAlive(BEE_AP_IP, existingWifi, 900)) {
                final Network net = existingWifi;
                mainHandler.post(() -> {
                    if (!destroyed) loadCarUi(BEE_AP_IP, net);
                });
                return;
            }
            mainHandler.post(() -> {
                if (destroyed) return;
                if (Build.VERSION.SDK_INT >= 29) {
                    requestBeeApNetwork();
                } else {
                    emitConnectState(
                            "error",
                            "Join Wi-Fi \"" + BEE_AP_SSID + "\" (password: " + BEE_AP_PASS + ") in Settings, then tap Connect to Bee."
                    );
                }
            });
        }, "bee-ap-check").start();
    }

    @SuppressLint("NewApi")
    private void requestBeeApNetwork() {
        releaseBeeApCallback();
        ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
        if (cm == null) {
            emitConnectState("error", "Wi-Fi service unavailable.");
            return;
        }
        emitConnectState("connecting", "Tap Connect on the popup to join " + BEE_AP_SSID + "...");
        try {
            WifiNetworkSpecifier specifier = new WifiNetworkSpecifier.Builder()
                    .setSsid(BEE_AP_SSID)
                    .setWpa2Passphrase(BEE_AP_PASS)
                    .build();
            NetworkRequest req = new NetworkRequest.Builder()
                    .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
                    .removeCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                    .setNetworkSpecifier(specifier)
                    .build();

            beeApCallback = new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(Network network) {
                    beeApNetwork = network;
                    bindProcessNetwork(network);
                    emitConnectState("connecting", "Joined " + BEE_AP_SSID + "! Waiting for car app...");
                    new Thread(() -> {
                        boolean alive = false;
                        for (int i = 0; i < 16; i++) {
                            if (destroyed || beeApNetwork != network) return;
                            if (isPiHttpAlive(BEE_AP_IP, network, 1000)) {
                                alive = true;
                                break;
                            }
                            try { Thread.sleep(300); } catch (InterruptedException ignored) { break; }
                        }
                        final boolean ready = alive;
                        mainHandler.post(() -> {
                            if (destroyed || beeApNetwork != network) return;
                            if (ready) {
                                loadCarUi(BEE_AP_IP, network);
                            } else {
                                emitConnectState("error", "Joined " + BEE_AP_SSID + ", but car app is still starting. Tap Connect to Bee again.");
                            }
                        });
                    }, "bee-ap-wait").start();
                }

                @Override
                public void onUnavailable() {
                    mainHandler.post(() -> {
                        if (destroyed) return;
                        releaseBeeApCallback();
                        bindProcessNetwork(null);
                        emitConnectState("error", "Could not connect to " + BEE_AP_SSID + ". Make sure Bee is powered on and tap Connect to Bee.");
                    });
                }

                @Override
                public void onLost(Network network) {
                    if (network != beeApNetwork) return;
                    mainHandler.post(() -> {
                        if (destroyed) return;
                        beeApNetwork = null;
                        bindProcessNetwork(null);
                        stopMicInternal();
                        offlineFallbackShown = true;
                        if (webView != null) webView.loadUrl(getOfflineUrl());
                        emitConnectState("disconnected", "Disconnected from " + BEE_AP_SSID + ". Tap Connect to Bee.");
                    });
                }
            };
            cm.requestNetwork(req, beeApCallback);
        } catch (Exception e) {
            releaseBeeApCallback();
            emitConnectState("error", "Wi-Fi connect error: " + e.getMessage());
        }
    }

    // ------------------------------------------------------------------ //
    // Secondary Fallback: Home Wi-Fi Discovery
    // ------------------------------------------------------------------ //

    private String udpDiscoverHost(Network wifiNet) {
        try (DatagramSocket sock = new DatagramSocket()) {
            if (wifiNet != null) {
                try { wifiNet.bindSocket(sock); } catch (Exception ignored) {}
            }
            sock.setBroadcast(true);
            sock.setSoTimeout(900);
            Set<String> targets = new LinkedHashSet<>();
            try {
                Enumeration<NetworkInterface> ifaces = NetworkInterface.getNetworkInterfaces();
                while (ifaces != null && ifaces.hasMoreElements()) {
                    NetworkInterface ni = ifaces.nextElement();
                    if (!ni.isUp() || ni.isLoopback()) continue;
                    for (InterfaceAddress ia : ni.getInterfaceAddresses()) {
                        InetAddress bcast = ia.getBroadcast();
                        if (bcast != null) targets.add(bcast.getHostAddress());
                    }
                }
            } catch (Exception ignored) {}
            targets.add("255.255.255.255");

            byte[] req = "CAR_AGENT_DISCOVER".getBytes(StandardCharsets.UTF_8);
            byte[] buf = new byte[1024];
            for (int round = 0; round < 2; round++) {
                for (String t : targets) {
                    try {
                        sock.send(new DatagramPacket(req, req.length, InetAddress.getByName(t), DISCOVER_PORT));
                    } catch (Exception ignored) {}
                }
                long deadline = System.currentTimeMillis() + 900L;
                while (System.currentTimeMillis() < deadline) {
                    try {
                        DatagramPacket in = new DatagramPacket(buf, buf.length);
                        sock.receive(in);
                        JSONObject obj = new JSONObject(new String(in.getData(), 0, in.getLength(), StandardCharsets.UTF_8));
                        String ip = obj.optString("ip", "").trim();
                        return !ip.isEmpty() ? ip : in.getAddress().getHostAddress();
                    } catch (java.net.SocketTimeoutException ignored) {
                        break;
                    } catch (Exception ignored) {}
                }
            }
        } catch (Exception ignored) {}
        return null;
    }

    private void connectHomeWifiInternal() {
        stopMicInternal();
        releaseBeeApCallback();
        bindProcessNetwork(null);
        emitConnectState("connecting", "Searching Home Wi-Fi for Orange Pi...");
        new Thread(() -> {
            Network wifiNet = findWifiNetwork();
            String found = null;
            if (isPiHttpAlive(BEE_AP_IP, wifiNet, 1000)) found = BEE_AP_IP;
            if (found == null) {
                String saved = prefs.getString(KEY_PI_HOST, DEFAULT_PI_HOST);
                if (isPiHttpAlive(saved, wifiNet, 1500)) found = saved;
            }
            if (found == null) {
                String udpIp = udpDiscoverHost(wifiNet);
                if (udpIp != null && isPiHttpAlive(udpIp, wifiNet, 1500)) found = udpIp;
            }
            if (found == null && isPiHttpAlive(MDNS_HOST, wifiNet, 1500)) {
                found = MDNS_HOST;
            }
            final String finalHost = found;
            final Network finalNet = wifiNet;
            mainHandler.post(() -> {
                if (destroyed) return;
                if (finalHost != null) {
                    loadCarUi(finalHost, finalNet);
                } else {
                    emitConnectState("error", "Orange Pi not found on Home Wi-Fi. Tap Connect to Bee instead.");
                    emitWifiState("unreachable", "Orange Pi not found on Home Wi-Fi.");
                }
            });
        }, "home-wifi-discover").start();
    }

    // ------------------------------------------------------------------ //
    // Native 16 kHz Wideband Mic Streamer (routed over active Car Wi-Fi)
    // ------------------------------------------------------------------ //

    private void emitMicState(boolean active, float peak, String msg) {
        String js = "window.onNativeMicState&&window.onNativeMicState("
                + active + "," + String.format(Locale.US, "%.3f", peak) + "," + JSONObject.quote(msg != null ? msg : "") + ");";
        mainHandler.post(() -> {
            if (webView != null && !destroyed) webView.evaluateJavascript(js, null);
        });
    }

    @SuppressLint("MissingPermission")
    private boolean startMicInternal() {
        stopMicInternal();
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            emitMicState(false, 0f, "Allow Microphone permission to start mic.");
            return false;
        }
        final int sampleRate = 16000;
        final int chunkBytes = 3200; // 100 ms mono 16-bit PCM
        final int minBuf = AudioRecord.getMinBufferSize(sampleRate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
        if (minBuf <= 0) {
            emitMicState(false, 0f, "Microphone buffer unavailable.");
            return false;
        }
        final int bufSize = Math.max(minBuf * 4, sampleRate * 2);
        try {
            audioRecord = new AudioRecord(
                    MediaRecorder.AudioSource.VOICE_RECOGNITION,
                    sampleRate,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    bufSize
            );
            if (audioRecord.getState() != AudioRecord.STATE_INITIALIZED) {
                audioRecord.release();
                audioRecord = new AudioRecord(
                        MediaRecorder.AudioSource.MIC,
                        sampleRate,
                        AudioFormat.CHANNEL_IN_MONO,
                        AudioFormat.ENCODING_PCM_16BIT,
                        bufSize
                );
            }
            if (audioRecord.getState() != AudioRecord.STATE_INITIALIZED) {
                audioRecord.release();
                audioRecord = null;
                emitMicState(false, 0f, "Could not initialize phone microphone.");
                return false;
            }
            audioRecord.startRecording();
        } catch (Exception e) {
            releaseAudioRecord();
            emitMicState(false, 0f, "Mic error: " + e.getMessage());
            return false;
        }

        final ArrayBlockingQueue<byte[]> queue = new ArrayBlockingQueue<>(40);
        micQueue = queue;
        micRunning = true;
        emitMicState(true, 0f, "Streaming live 16 kHz mic over Car Wi-Fi...");
        final String endpoint = activeHttpOrigin() + "/audio/mic";

        micCaptureThread = new Thread(() -> {
            Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO);
            byte[] buf = new byte[chunkBytes];
            long lastEmit = 0;
            while (micRunning && audioRecord != null) {
                int read;
                try {
                    read = audioRecord.read(buf, 0, buf.length);
                } catch (Exception ignored) {
                    break;
                }
                if (read <= 0) continue;

                byte[] frame = Arrays.copyOf(buf, read);
                float peak = 0f;
                if (ttsPlaying || System.currentTimeMillis() < ttsMuteUntil) {
                    Arrays.fill(frame, (byte) 0);
                } else {
                    int maxAbs = 0;
                    for (int i = 0; i + 1 < read; i += 4) {
                        short s = (short) ((frame[i] & 0xFF) | (frame[i + 1] << 8));
                        int a = Math.abs((int) s);
                        if (a > maxAbs) maxAbs = a;
                    }
                    peak = Math.min(1f, maxAbs / 32768f);
                }

                long now = System.currentTimeMillis();
                if (now - lastEmit >= 200) {
                    lastEmit = now;
                    emitMicState(true, peak, "");
                }

                if (!queue.offer(frame)) {
                    queue.poll();
                    queue.offer(frame);
                }
            }
            releaseAudioRecord();
        }, "bee-mic-cap");

        micSenderThread = new Thread(() -> {
            long lastErrEmit = 0;
            while (micRunning) {
                byte[] first;
                try {
                    first = queue.poll(250, TimeUnit.MILLISECONDS);
                } catch (InterruptedException ignored) {
                    if (!micRunning) break;
                    continue;
                }
                if (first == null) continue;

                ByteArrayOutputStream batch = new ByteArrayOutputStream(16384);
                try {
                    batch.write(first);
                    while (micRunning && batch.size() < 8000) {
                        byte[] next = queue.poll(120, TimeUnit.MILLISECONDS);
                        if (next == null) break;
                        batch.write(next);
                    }
                    while (batch.size() < 48000) {
                        byte[] extra = queue.poll();
                        if (extra == null) break;
                        batch.write(extra);
                    }
                } catch (Exception ignored) {
                    continue;
                }

                byte[] payload = batch.toByteArray();
                if (payload.length == 0) continue;

                HttpURLConnection conn = null;
                try {
                    Network net = activeHttpNetwork();
                    URL url = new URL(endpoint);
                    conn = (net != null) ? (HttpURLConnection) net.openConnection(url)
                            : (HttpURLConnection) url.openConnection();
                    conn.setRequestMethod("POST");
                    conn.setConnectTimeout(2500);
                    conn.setReadTimeout(3500);
                    conn.setDoOutput(true);
                    conn.setFixedLengthStreamingMode(payload.length);
                    conn.setRequestProperty("Content-Type", "application/octet-stream");
                    conn.setRequestProperty("Connection", "close");
                    try (OutputStream os = conn.getOutputStream()) {
                        os.write(payload);
                        os.flush();
                    }
                    int code = conn.getResponseCode();
                    if (code >= 400) {
                        long now = System.currentTimeMillis();
                        if (now - lastErrEmit >= 1000) {
                            lastErrEmit = now;
                            emitMicState(true, -1f, "Mic packet failed (Wi-Fi).");
                        }
                    }
                } catch (Exception e) {
                    long now = System.currentTimeMillis();
                    if (now - lastErrEmit >= 1000) {
                        lastErrEmit = now;
                        emitMicState(true, -1f, "Mic packet failed (Wi-Fi).");
                    }
                } finally {
                    if (conn != null) conn.disconnect();
                }
            }
            emitMicState(false, 0f, "");
        }, "bee-mic-send");

        micCaptureThread.start();
        micSenderThread.start();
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

    private void stopMicInternal() {
        micRunning = false;
        releaseAudioRecord();
        Thread cap = micCaptureThread;
        micCaptureThread = null;
        if (cap != null) cap.interrupt();
        Thread send = micSenderThread;
        micSenderThread = null;
        if (send != null) send.interrupt();
        ArrayBlockingQueue<byte[]> q = micQueue;
        micQueue = null;
        if (q != null) q.clear();
        emitMicState(false, 0f, "");
    }

    // ------------------------------------------------------------------ //
    // In-App 1-Tap APK Self-Updater (over Bee-Car-WiFi or Home Wi-Fi)
    // ------------------------------------------------------------------ //

    private void emitUpdateState(String state, String msg) {
        String js = "window.onNativeUpdateState&&window.onNativeUpdateState("
                + JSONObject.quote(state) + "," + JSONObject.quote(msg) + ");";
        mainHandler.post(() -> {
            if (webView != null && !destroyed) webView.evaluateJavascript(js, null);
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
        final String apkUrl = activeHttpOrigin() + "/download/BeeCar.apk";
        emitUpdateState("downloading", "Downloading update...");
        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                Network net = activeHttpNetwork();
                URL url = new URL(apkUrl);
                conn = (net != null) ? (HttpURLConnection) net.openConnection(url)
                        : (HttpURLConnection) url.openConnection();
                conn.setConnectTimeout(5000);
                conn.setReadTimeout(20000);
                int code = conn.getResponseCode();
                if (code != 200) {
                    emitUpdateState("error", "Server returned HTTP " + code);
                    return;
                }
                int total = conn.getContentLength();
                File apk = new File(getCacheDir(), ApkProvider.APK_NAME);
                byte[] buf = new byte[8192];
                int readTotal = 0, lastPct = -1;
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
                try (InputStream chk = new FileInputStream(apk)) {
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
                emitUpdateState("error", "Connect to Bee-Car-WiFi to update.");
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "apk-update").start();
    }

    @SuppressLint("MissingPermission")
    private void startNativeGpsInternal() {
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.ACCESS_FINE_LOCATION}, REQ_PERMS);
            return;
        }
        stopNativeGpsInternal();
        locationManager = (LocationManager) getSystemService(Context.LOCATION_SERVICE);
        if (locationManager == null) return;
        gpsListener = new LocationListener() {
            @Override
            public void onLocationChanged(Location loc) {
                if (loc == null || destroyed) return;
                String js = String.format(
                        Locale.US,
                        "window.onNativeGps&&window.onNativeGps(%.7f,%.7f,%.1f);",
                        loc.getLatitude(), loc.getLongitude(), loc.getAccuracy()
                );
                mainHandler.post(() -> {
                    if (webView != null && !destroyed) webView.evaluateJavascript(js, null);
                });
            }
        };
        try {
            if (locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
                locationManager.requestLocationUpdates(LocationManager.GPS_PROVIDER, 1500L, 1.0f, gpsListener, Looper.getMainLooper());
            }
            if (locationManager.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
                locationManager.requestLocationUpdates(LocationManager.NETWORK_PROVIDER, 2500L, 2.0f, gpsListener, Looper.getMainLooper());
            }
        } catch (Exception ignored) {}
    }

    private void stopNativeGpsInternal() {
        if (locationManager != null && gpsListener != null) {
            try { locationManager.removeUpdates(gpsListener); } catch (Exception ignored) {}
        }
        gpsListener = null;
    }

    public class NativeBridge {
        @JavascriptInterface public boolean isAvailable() { return true; }
        @JavascriptInterface public String getPiHost() { return currentHost != null ? currentHost : BEE_AP_IP; }
        @JavascriptInterface public void connectToBee() { mainHandler.post(() -> connectToBeeInternal()); }
        @JavascriptInterface public void connectHomeWifi() { mainHandler.post(() -> connectHomeWifiInternal()); }
        @JavascriptInterface public void rediscoverPi() { mainHandler.post(() -> connectHomeWifiInternal()); }

        @JavascriptInterface
        public void setPiHost(String host) {
            if (host == null || host.trim().isEmpty()) return;
            final String clean = host.trim();
            emitWifiState("checking", "Checking connection to " + clean + "...");
            new Thread(() -> {
                Network net = activeHttpNetwork();
                boolean ok = isPiHttpAlive(clean, net, 1500);
                mainHandler.post(() -> {
                    if (destroyed) return;
                    if (ok) {
                        loadCarUi(clean, net);
                    } else {
                        emitWifiState("unreachable", "Can't reach " + clean + " yet.");
                    }
                });
            }, "set-pi-host").start();
        }

        @JavascriptInterface public void startNativeGps() { mainHandler.post(() -> startNativeGpsInternal()); }
        @JavascriptInterface public void stopNativeGps() { mainHandler.post(() -> stopNativeGpsInternal()); }
        @JavascriptInterface public boolean startWifiMic() { mainHandler.post(() -> startMicInternal()); return true; }
        @JavascriptInterface public void stopMic() { mainHandler.post(() -> stopMicInternal()); }

        @JavascriptInterface
        public void setTtsPlaying(boolean playing) {
            ttsPlaying = playing;
            if (!playing) {
                ttsMuteUntil = System.currentTimeMillis() + 450L;
            }
        }

        @JavascriptInterface
        public int getAppVersionCode() {
            try {
                PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
                return Build.VERSION.SDK_INT >= 28 ? (int) info.getLongVersionCode() : getLegacyVersionCode(info);
            } catch (Exception ignored) { return 0; }
        }

        @JavascriptInterface
        public String getAppVersionName() {
            try {
                PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
                return info.versionName != null ? info.versionName : "2.0";
            } catch (Exception ignored) { return "2.0"; }
        }

        @JavascriptInterface public void updateApp() { mainHandler.post(() -> startAppUpdateInternal()); }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode != REQ_PERMS || permissions == null || grantResults == null) return;
        for (int i = 0; i < permissions.length && i < grantResults.length; i++) {
            if (Manifest.permission.RECORD_AUDIO.equals(permissions[i])
                    && grantResults[i] == PackageManager.PERMISSION_GRANTED) {
                mainHandler.post(() -> {
                    if (webView != null && !destroyed) {
                        webView.evaluateJavascript("window.onNativeMicPermissionGranted&&window.onNativeMicPermissionGranted();", null);
                    }
                });
                break;
            }
        }
    }

    @SuppressWarnings("deprecation")
    private int getLegacyVersionCode(PackageInfo info) { return info.versionCode; }

    @SuppressWarnings("deprecation")
    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) webView.goBack();
        else super.onBackPressed();
    }

    @Override
    protected void onDestroy() {
        destroyed = true;
        releaseBeeApCallback();
        bindProcessNetwork(null);
        stopNativeGpsInternal();
        stopMicInternal();
        if (webView != null) {
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
