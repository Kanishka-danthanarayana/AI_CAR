package com.bee.car;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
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

import org.json.JSONArray;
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
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.Socket;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.Enumeration;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;

public class MainActivity extends Activity {
    private static final String PREFS_NAME = "bee_car_prefs";
    private static final String KEY_PI_HOST = "pi_host";
    private static final String KEY_BT_MAC = "bt_mac";
    private static final String KEY_CONN_MODE = "conn_mode";
    private static final String DEFAULT_PI_HOST = "192.168.8.38";
    private static final String MDNS_HOST = "orangepizero3w.local";
    private static final int DISCOVER_PORT = 8766;
    private static final int HTTP_PORT = 8080;
    private static final int HTTPS_PORT = 8443;
    private static final String OFFLINE_URL = "file:///android_asset/phone.html";
    private static final int REQ_PERMS = 1001;

    private WebView webView;
    private SharedPreferences prefs;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private volatile String currentHost = "";
    private volatile String savedBtMac = "";
    private volatile String connMode = "wifi";
    private volatile boolean offlineFallbackShown = false;
    private volatile boolean destroyed = false;
    private ConnectivityManager.NetworkCallback wifiCallback;
    private Runnable wifiRetryTask;

    // Native Android GPS listener (works on http:// and BT tunnel without HTTPS geolocation)
    private LocationManager locationManager;
    private LocationListener gpsListener;

    // Pure Classic Bluetooth RFCOMM HTTP tunnel (no BLE scan — avoids UWE5622 LE+ACL collision!)
    private BtTunnel btTunnel;
    private volatile int activeBtPort = 0;
    private volatile String activeBtBaseUrl = "";
    private volatile String connectedBtMac = "";
    private BluetoothAdapter discoveryAdapter;
    private BroadcastReceiver discoveryReceiver;
    private boolean scanning = false;
    private Runnable scanTimeoutTask;
    private int btRetries = 0;

    // Interactive Classic BT Device Picker state
    private final LinkedHashMap<String, JSONObject> discoveredBt = new LinkedHashMap<>();
    private BluetoothAdapter pickerAdapter;
    private BroadcastReceiver pickerReceiver;
    private boolean pickerScanning = false;
    private Runnable pickerTimeoutTask;

    // Native 16 kHz wideband mic streamer (decoupled capture + batched HTTP sender over Wi-Fi OR BT)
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
        currentHost = prefs.getString(KEY_PI_HOST, DEFAULT_PI_HOST);
        savedBtMac = prefs.getString(KEY_BT_MAC, "");
        connMode = "bt".equals(prefs.getString(KEY_CONN_MODE, "wifi")) ? "bt" : "wifi";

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
                if (request != null && request.isForMainFrame()) {
                    if ("bt".equals(connMode) && btTunnel != null && btTunnel.isConnected()) {
                        return;
                    }
                    if (!offlineFallbackShown) {
                        offlineFallbackShown = true;
                        view.loadUrl(getOfflineUrl());
                    }
                    if ("wifi".equals(connMode)) {
                        scheduleWifiRetry();
                    }
                }
            }
        });

        setContentView(webView);
        requestAppPermissions();
        registerWifiNetworkCallback();
        if ("bt".equals(connMode)) {
            offlineFallbackShown = true;
            webView.loadUrl(getOfflineUrl());
            if (savedBtMac != null && !savedBtMac.isEmpty()) {
                mainHandler.postDelayed(() -> {
                    if ("bt".equals(connMode) && !destroyed) connectBtTunnel();
                }, 350);
            }
        } else {
            discoverAndLoad();
        }
    }

    private String activeHttpOrigin() {
        if ("bt".equals(connMode) && btTunnel != null && btTunnel.isConnected() && activeBtPort > 0) {
            return "http://127.0.0.1:" + activeBtPort;
        }
        String host = (currentHost != null && !currentHost.isEmpty()) ? currentHost : DEFAULT_PI_HOST;
        return "http://" + host + ":" + HTTP_PORT;
    }

    private void emitWifiState(String state, String msg) {
        String js = "window.onNativeWifiState&&window.onNativeWifiState("
                + JSONObject.quote(state) + "," + JSONObject.quote(msg != null ? msg : "") + ");";
        mainHandler.post(() -> {
            if (webView != null && !destroyed) webView.evaluateJavascript(js, null);
        });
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

    private void bindWifiProcessNetwork(Network net) {
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm != null && net != null) cm.bindProcessToNetwork(net);
        } catch (Exception ignored) {}
    }

    private void unbindProcessNetwork() {
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm != null) cm.bindProcessToNetwork(null);
        } catch (Exception ignored) {}
    }

    private void registerWifiNetworkCallback() {
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm == null) return;
            NetworkRequest req = new NetworkRequest.Builder()
                    .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
                    .build();
            wifiCallback = new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(Network network) {
                    mainHandler.post(() -> {
                        if (!destroyed && "wifi".equals(connMode) && offlineFallbackShown) {
                            discoverAndLoad();
                        }
                    });
                }
            };
            cm.registerNetworkCallback(req, wifiCallback);
        } catch (Exception ignored) {}
    }

    private void unregisterWifiNetworkCallback() {
        if (wifiCallback == null) return;
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm != null) cm.unregisterNetworkCallback(wifiCallback);
        } catch (Exception ignored) {}
        wifiCallback = null;
    }

    private void cancelWifiRetry() {
        if (wifiRetryTask != null) {
            mainHandler.removeCallbacks(wifiRetryTask);
            wifiRetryTask = null;
        }
    }

    private void scheduleWifiRetry() {
        cancelWifiRetry();
        if (destroyed || !"wifi".equals(connMode)) return;
        wifiRetryTask = () -> {
            wifiRetryTask = null;
            if (!destroyed && "wifi".equals(connMode) && offlineFallbackShown) {
                discoverAndLoad();
            }
        };
        mainHandler.postDelayed(wifiRetryTask, 6000);
    }

    private boolean isPiHttpAlive(String host, Network wifiNet, int timeoutMs) {
        if (host == null || host.trim().isEmpty()) return false;
        HttpURLConnection conn = null;
        try {
            URL url = new URL("http://" + host.trim() + ":" + HTTP_PORT + "/api/status");
            conn = (wifiNet != null) ? (HttpURLConnection) wifiNet.openConnection(url)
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
        if (h.equals(MDNS_HOST) || h.equals("orangepizero3w") || h.equals("localhost") || h.equals("127.0.0.1")) return true;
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

    private void requestAppPermissions() {
        List<String> needed = new ArrayList<>();
        for (String p : new String[]{Manifest.permission.RECORD_AUDIO, Manifest.permission.ACCESS_FINE_LOCATION}) {
            if (checkSelfPermission(p) != PackageManager.PERMISSION_GRANTED) needed.add(p);
        }
        if (Build.VERSION.SDK_INT >= 31) {
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN) != PackageManager.PERMISSION_GRANTED)
                needed.add(Manifest.permission.BLUETOOTH_SCAN);
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED)
                needed.add(Manifest.permission.BLUETOOTH_CONNECT);
        }
        if (!needed.isEmpty()) requestPermissions(needed.toArray(new String[0]), REQ_PERMS);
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

    private String getOfflineUrl() {
        File cached = new File(getFilesDir(), "phone_cached.html");
        if (cached.exists() && cached.length() > 1000) return "file://" + cached.getAbsolutePath();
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
                    try (FileOutputStream fos = new FileOutputStream(tmp)) { fos.write(data); }
                    tmp.renameTo(new File(getFilesDir(), "phone_cached.html"));
                }
            } catch (Exception ignored) {
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "ui-cache").start();
    }

    private void discoverAndLoad() {
        cancelWifiRetry();
        new Thread(() -> {
            Network wifiNet = findWifiNetwork();
            String found = null;
            String saved = prefs.getString(KEY_PI_HOST, DEFAULT_PI_HOST);
            if (isPiHttpAlive(saved, wifiNet, 1800)) found = saved;
            if (found == null) {
                String udpIp = udpDiscoverHost(wifiNet);
                if (udpIp != null && isPiHttpAlive(udpIp, wifiNet, 1800)) found = udpIp;
            }
            if (found == null) {
                try {
                    if (isPiHttpAlive(MDNS_HOST, wifiNet, 1800)) {
                        found = MDNS_HOST;
                    }
                } catch (Exception ignored) {}
            }
            final String finalHost = found;
            final Network finalNet = wifiNet;
            mainHandler.post(() -> {
                if (destroyed || !"wifi".equals(connMode)) return;
                if (finalHost != null) {
                    cancelWifiRetry();
                    if (finalNet != null) bindWifiProcessNetwork(finalNet);
                    offlineFallbackShown = false;
                    currentHost = finalHost;
                    prefs.edit().putString(KEY_PI_HOST, finalHost).apply();
                    emitWifiState("connected", "Connected to Bee-Car on Wi-Fi (" + finalHost + ").");
                    webView.loadUrl("http://" + finalHost + ":" + HTTP_PORT + "/phone?t=" + System.currentTimeMillis());
                    cacheOfflinePhoneUi(finalHost);
                } else {
                    unbindProcessNetwork();
                    if (!offlineFallbackShown) {
                        offlineFallbackShown = true;
                        webView.loadUrl(getOfflineUrl());
                    }
                    emitWifiState("unreachable", "Wi-Fi car not found yet. Retrying automatically (or tap BT)...");
                    scheduleWifiRetry();
                }
            });
        }, "pi-discover").start();
    }

    // ------------------------------------------------------------------ //
    // Unified Bluetooth RFCOMM Tunnel (full HTTP/Voice/Mic/Camera over BT)
    // ------------------------------------------------------------------ //

    private void emitBleState(String state, String msg) {
        String js = "window.onNativeBleState&&window.onNativeBleState("
                + JSONObject.quote(state) + "," + JSONObject.quote(msg) + ");";
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript(js, null);
        });
    }

    @SuppressLint("MissingPermission")
    private void stopBtScan() {
        if (scanTimeoutTask != null) {
            mainHandler.removeCallbacks(scanTimeoutTask);
            scanTimeoutTask = null;
        }
        if (discoveryReceiver != null) {
            try { unregisterReceiver(discoveryReceiver); } catch (Exception ignored) {}
            discoveryReceiver = null;
        }
        if (scanning && discoveryAdapter != null) {
            try { discoveryAdapter.cancelDiscovery(); } catch (Exception ignored) {}
        }
        scanning = false;
        discoveryAdapter = null;
    }

    private void closeBtTunnel() {
        stopBtScan();
        stopBtDeviceScanInternal();
        connectedBtMac = "";
        activeBtPort = 0;
        activeBtBaseUrl = "";
        BtTunnel t = btTunnel;
        btTunnel = null;
        if (t != null) t.close();
    }

    private void emitBtScanError(String msg) {
        String js = "window.onNativeBtScanError&&window.onNativeBtScanError(" + JSONObject.quote(msg) + ");";
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript(js, null);
        });
    }

    private void emitBtScanDone() {
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript("window.onNativeBtScanDone&&window.onNativeBtScanDone();", null);
        });
    }

    private void emitBtDevices() {
        List<JSONObject> list;
        synchronized (discoveredBt) {
            list = new ArrayList<>(discoveredBt.values());
        }
        Collections.sort(list, (a, b) -> {
            int pa = btSortPriority(a);
            int pb = btSortPriority(b);
            if (pa != pb) return Integer.compare(pa, pb);
            String na = a.optString("name", "").toLowerCase(Locale.US);
            String nb = b.optString("name", "").toLowerCase(Locale.US);
            return na.compareTo(nb);
        });
        JSONArray arr = new JSONArray();
        for (JSONObject o : list) arr.put(o);
        String js = "window.onNativeBtDevices&&window.onNativeBtDevices(" + arr.toString() + ");";
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript(js, null);
        });
    }

    private int btSortPriority(JSONObject o) {
        if (o.optBoolean("connected", false)) return 0;
        String n = o.optString("name", "");
        if (n.startsWith("Bee") || n.toLowerCase(Locale.US).contains("orangepi")) return 1;
        if (o.optBoolean("paired", false)) return 2;
        return 3;
    }

    @SuppressLint("MissingPermission")
    private void stopBtDeviceScanInternal() {
        if (pickerTimeoutTask != null) {
            mainHandler.removeCallbacks(pickerTimeoutTask);
            pickerTimeoutTask = null;
        }
        if (pickerReceiver != null) {
            try { unregisterReceiver(pickerReceiver); } catch (Exception ignored) {}
            pickerReceiver = null;
        }
        if (pickerScanning && pickerAdapter != null) {
            try { pickerAdapter.cancelDiscovery(); } catch (Exception ignored) {}
        }
        pickerScanning = false;
        pickerAdapter = null;
    }

    @SuppressLint("MissingPermission")
    private void startBtDeviceScanInternal() {
        if (!hasBlePermissions()) {
            requestAppPermissions();
            emitBtScanError("Allow Bluetooth permission and tap Scan again.");
            return;
        }
        BluetoothManager bm = (BluetoothManager) getSystemService(Context.BLUETOOTH_SERVICE);
        BluetoothAdapter adapter = bm != null ? bm.getAdapter() : null;
        if (adapter == null || !adapter.isEnabled()) {
            emitBtScanError("Turn on Bluetooth on your phone first.");
            return;
        }

        stopBtScan();
        stopBtDeviceScanInternal();

        String activeMac = (btTunnel != null && btTunnel.isConnected() && connectedBtMac != null)
                ? connectedBtMac.toUpperCase(Locale.US) : "";

        synchronized (discoveredBt) {
            discoveredBt.clear();
            try {
                Set<BluetoothDevice> bonded = adapter.getBondedDevices();
                if (bonded != null) {
                    for (BluetoothDevice d : bonded) {
                        String mac = d.getAddress();
                        if (mac == null || mac.isEmpty()) continue;
                        String upMac = mac.toUpperCase(Locale.US);
                        String name = d.getName();
                        if (name == null || name.trim().isEmpty()) name = upMac;
                        JSONObject item = new JSONObject();
                        item.put("name", name);
                        item.put("mac", upMac);
                        item.put("paired", true);
                        item.put("connected", upMac.equals(activeMac));
                        item.put("rssi", JSONObject.NULL);
                        discoveredBt.put(upMac, item);
                    }
                }
            } catch (Exception ignored) {}
        }
        emitBtDevices();

        pickerAdapter = adapter;
        pickerScanning = true;
        pickerReceiver = new BroadcastReceiver() {
            @Override
            public void onReceive(Context context, Intent intent) {
                String action = intent.getAction();
                if (BluetoothAdapter.ACTION_DISCOVERY_FINISHED.equals(action)) {
                    stopBtDeviceScanInternal();
                    emitBtScanDone();
                    return;
                }
                if (!BluetoothDevice.ACTION_FOUND.equals(action)) return;
                BluetoothDevice dev = (Build.VERSION.SDK_INT >= 33)
                        ? intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE, BluetoothDevice.class)
                        : getLegacyBtDevice(intent);
                if (dev == null) return;
                String mac = dev.getAddress();
                if (mac == null || mac.isEmpty()) return;
                String upMac = mac.toUpperCase(Locale.US);
                String name = dev.getName();
                if (name == null || name.trim().isEmpty()) {
                    name = intent.getStringExtra(BluetoothDevice.EXTRA_NAME);
                }
                if (name == null || name.trim().isEmpty()) name = upMac;
                int rssi = intent.getShortExtra(BluetoothDevice.EXTRA_RSSI, Short.MIN_VALUE);
                boolean paired = false;
                try { paired = dev.getBondState() == BluetoothDevice.BOND_BONDED; } catch (Exception ignored) {}
                String curActive = (btTunnel != null && btTunnel.isConnected() && connectedBtMac != null)
                        ? connectedBtMac.toUpperCase(Locale.US) : "";
                try {
                    synchronized (discoveredBt) {
                        JSONObject prev = discoveredBt.get(upMac);
                        JSONObject item = prev != null ? prev : new JSONObject();
                        item.put("mac", upMac);
                        if (!name.equals(upMac) || !item.has("name")) item.put("name", name);
                        item.put("paired", paired || item.optBoolean("paired", false));
                        item.put("connected", upMac.equals(curActive));
                        if (rssi != Short.MIN_VALUE) item.put("rssi", rssi);
                        else if (!item.has("rssi")) item.put("rssi", JSONObject.NULL);
                        discoveredBt.put(upMac, item);
                    }
                    emitBtDevices();
                } catch (Exception ignored) {}
            }
        };

        try {
            IntentFilter filter = new IntentFilter();
            filter.addAction(BluetoothDevice.ACTION_FOUND);
            filter.addAction(BluetoothAdapter.ACTION_DISCOVERY_FINISHED);
            registerReceiver(pickerReceiver, filter);
            adapter.startDiscovery();
        } catch (Exception e) {
            stopBtDeviceScanInternal();
            emitBtScanError("Bluetooth scan error: " + e.getMessage());
            return;
        }

        pickerTimeoutTask = () -> {
            if (!pickerScanning) return;
            stopBtDeviceScanInternal();
            emitBtScanDone();
        };
        mainHandler.postDelayed(pickerTimeoutTask, 10000);
    }

    @SuppressLint("MissingPermission")
    private void connectBtTunnel() {
        if (!hasBlePermissions()) {
            requestAppPermissions();
            emitBleState("error", "Allow Bluetooth permission and tap BT again.");
            return;
        }
        BluetoothManager bm = (BluetoothManager) getSystemService(Context.BLUETOOTH_SERVICE);
        BluetoothAdapter adapter = bm != null ? bm.getAdapter() : null;
        if (adapter == null || !adapter.isEnabled()) {
            emitBleState("error", "Turn on Bluetooth on your phone first.");
            return;
        }

        closeBtTunnel();

        // 1. Saved Pi Bluetooth MAC (learned automatically on Wi-Fi or first scan)
        if (savedBtMac != null && !savedBtMac.isEmpty()) {
            try {
                startTunnelToDevice(adapter.getRemoteDevice(savedBtMac));
                return;
            } catch (Exception ignored) {}
        }

        // 2. Paired device named Bee-Car / orangepizero3w
        try {
            Set<BluetoothDevice> bonded = adapter.getBondedDevices();
            if (bonded != null) {
                for (BluetoothDevice d : bonded) {
                    String n = d.getName();
                    if (n != null && (n.startsWith("Bee") || n.toLowerCase(Locale.US).contains("orangepi"))) {
                        startTunnelToDevice(d);
                        return;
                    }
                }
            }
        } catch (Exception ignored) {}

        // 3. Classic Bluetooth discovery (avoids LE+ACL collision on Orange Pi UWE5622)
        discoveryAdapter = adapter;
        scanning = true;
        emitBleState("connecting", "Searching for Bee-Car (Bluetooth)...");

        discoveryReceiver = new BroadcastReceiver() {
            @Override
            public void onReceive(Context context, Intent intent) {
                if (!BluetoothDevice.ACTION_FOUND.equals(intent.getAction())) return;
                BluetoothDevice dev = (Build.VERSION.SDK_INT >= 33)
                        ? intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE, BluetoothDevice.class)
                        : getLegacyBtDevice(intent);
                if (dev == null) return;
                String name = dev.getName();
                if (name != null && (name.startsWith("Bee") || name.toLowerCase(Locale.US).contains("orangepi"))) {
                    stopBtScan();
                    startTunnelToDevice(dev);
                }
            }
        };
        try {
            registerReceiver(discoveryReceiver, new IntentFilter(BluetoothDevice.ACTION_FOUND));
            adapter.startDiscovery();
        } catch (Exception e) {
            stopBtScan();
            emitBleState("error", "Bluetooth discovery error: " + e.getMessage());
            return;
        }

        scanTimeoutTask = () -> {
            if (!scanning) return;
            stopBtScan();
            emitBleState("disconnected", "Bee-Car not found. Make sure the Pi is powered on.");
        };
        mainHandler.postDelayed(scanTimeoutTask, 10000);
    }

    @SuppressWarnings("deprecation")
    private BluetoothDevice getLegacyBtDevice(Intent intent) {
        return intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE);
    }

    private void startTunnelToDevice(final BluetoothDevice dev) {
        final String mac = dev.getAddress();
        if (mac != null && !mac.isEmpty()) {
            savedBtMac = mac;
            prefs.edit().putString(KEY_BT_MAC, mac).apply();
        }
        final BtTunnel[] holder = new BtTunnel[1];
        final BtTunnel tunnel = new BtTunnel(new BtTunnel.Listener() {
            @Override
            public void onState(String state, String msg) {
                if (btTunnel != holder[0]) return;
                emitBleState(state, msg);
            }

            @Override
            public void onConnected(String deviceName, String connectedMac, int localPort) {
                if (btTunnel != holder[0]) return;
                btRetries = 0;
                activeBtPort = localPort;
                activeBtBaseUrl = "http://127.0.0.1:" + localPort + "/phone";
                MainActivity.this.connectedBtMac = connectedMac != null ? connectedMac.toUpperCase(Locale.US) : "";
                mainHandler.post(() -> {
                    if (destroyed || btTunnel != holder[0] || !"bt".equals(connMode)) return;
                    unbindProcessNetwork();
                    cancelWifiRetry();
                    offlineFallbackShown = false;
                    emitBleState("connected", "Bluetooth tunnel connected to " + deviceName + "!");
                    String cur = webView != null ? webView.getUrl() : null;
                    if (cur == null || !cur.startsWith(activeBtBaseUrl)) {
                        webView.loadUrl(activeBtBaseUrl + "?t=" + System.currentTimeMillis());
                    }
                });
            }

            @Override
            public void onDisconnected(String reason) {
                if (btTunnel != holder[0]) return;
                activeBtPort = 0;
                activeBtBaseUrl = "";
                MainActivity.this.connectedBtMac = "";
                mainHandler.post(() -> {
                    if (destroyed || btTunnel != holder[0] || !"bt".equals(connMode)) return;
                    if (btRetries < 2) {
                        btRetries++;
                        emitBleState("connecting", "Reconnecting Bluetooth (" + btRetries + "/2)...");
                        mainHandler.postDelayed(() -> {
                            if (!destroyed && "bt".equals(connMode) && (btTunnel == null || !btTunnel.isHealthy())) {
                                connectBtTunnel();
                            }
                        }, 800);
                        return;
                    }
                    btRetries = 0;
                    emitBleState("disconnected", reason);
                });
            }
        });
        holder[0] = tunnel;
        btTunnel = tunnel;
        BluetoothManager bm = (BluetoothManager) getSystemService(Context.BLUETOOTH_SERVICE);
        BluetoothAdapter adapter = bm != null ? bm.getAdapter() : null;
        tunnel.connect(dev, adapter);
    }

    // ------------------------------------------------------------------ //
    // Native 16 kHz Wideband Mic Streamer (works on Wi-Fi AND BT!)
    // ------------------------------------------------------------------ //

    private void emitMicState(boolean active, float peak, String msg) {
        String js = "window.onNativeMicState&&window.onNativeMicState("
                + active + "," + String.format(Locale.US, "%.3f", peak) + "," + JSONObject.quote(msg != null ? msg : "") + ");";
        mainHandler.post(() -> {
            if (webView != null) webView.evaluateJavascript(js, null);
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
        final int bufSize = Math.max(minBuf * 4, sampleRate * 2); // >= 1.0 s ring buffer
        try {
            // Prefer wideband ASR source (VOICE_RECOGNITION); fall back to raw MIC if unavailable.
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
        final String modeLabel = "bt".equals(connMode) ? "Bluetooth" : "Wi-Fi";
        emitMicState(true, 0f, "Streaming live mic over " + modeLabel + "...");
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
                    // Drain hardware buffer continuously while zero-filling so TTS never echoes into Whisper.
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
                    // Target ~250 ms batch (8000 bytes at 16 kHz mono 16-bit) to reduce HTTP/RFCOMM overhead.
                    while (micRunning && batch.size() < 8000) {
                        byte[] next = queue.poll(120, TimeUnit.MILLISECONDS);
                        if (next == null) break;
                        batch.write(next);
                    }
                    // Immediately drain any backlog up to 48 KB (under server _MAX_POST_BYTES = 64 KB).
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
                    conn = (HttpURLConnection) new URL(endpoint).openConnection();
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
                            emitMicState(true, -1f, "Mic packet failed (" + modeLabel + ").");
                        }
                    }
                } catch (Exception e) {
                    long now = System.currentTimeMillis();
                    if (now - lastErrEmit >= 1000) {
                        lastErrEmit = now;
                        emitMicState(true, -1f, "Mic packet failed (" + modeLabel + ").");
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
    // In-App 1-Tap APK Self-Updater (works over Wi-Fi AND BT tunnel!)
    // ------------------------------------------------------------------ //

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
        final String apkUrl = activeHttpOrigin() + "/download/BeeCar.apk";
        emitUpdateState("downloading", "Downloading update...");
        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                conn = (HttpURLConnection) new URL(apkUrl).openConnection();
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
                emitUpdateState("error", "Connect to Bee-Car to update.");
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

    public class BleBridge {
        @JavascriptInterface public boolean isAvailable() { return true; }
        @JavascriptInterface public String getPiHost() { return currentHost != null ? currentHost : DEFAULT_PI_HOST; }
        @JavascriptInterface public String getConnMode() { return connMode; }
        @JavascriptInterface public boolean isBtTunnelActive() { return btTunnel != null && btTunnel.isHealthy(); }

        @JavascriptInterface
        public void saveBtMac(String mac) {
            if (mac == null) return;
            String clean = mac.trim().toUpperCase(Locale.US);
            if (clean.length() == 17 && !clean.equals(savedBtMac)) {
                savedBtMac = clean;
                prefs.edit().putString(KEY_BT_MAC, clean).apply();
            }
        }

        @JavascriptInterface
        public void setConnMode(String mode) {
            final String next = "bt".equalsIgnoreCase(mode) ? "bt" : "wifi";
            connMode = next;
            prefs.edit().putString(KEY_CONN_MODE, next).apply();
            mainHandler.post(() -> {
                stopMicInternal();
                btRetries = 0;
                if ("bt".equals(next)) {
                    cancelWifiRetry();
                    // Only reuse existing RFCOMM tunnel if it is actively healthy!
                    if (btTunnel != null && btTunnel.isHealthy() && activeBtPort > 0) {
                        unbindProcessNetwork();
                        offlineFallbackShown = false;
                        emitBleState("connected", "Bluetooth tunnel ready.");
                        String base = "http://127.0.0.1:" + activeBtPort + "/phone";
                        webView.loadUrl(base + "?t=" + System.currentTimeMillis());
                    } else {
                        connectBtTunnel();
                    }
                } else {
                    // Keep btTunnel warm in background while discovering Wi-Fi
                    discoverAndLoad();
                }
            });
        }

        @JavascriptInterface
        public void startBtDeviceScan() {
            mainHandler.post(() -> startBtDeviceScanInternal());
        }

        @JavascriptInterface
        public void stopBtDeviceScan() {
            mainHandler.post(() -> stopBtDeviceScanInternal());
        }

        @SuppressLint("MissingPermission")
        @JavascriptInterface
        public void connectBtDevice(String mac, String name) {
            if (mac == null || mac.trim().isEmpty()) return;
            final String cleanMac = mac.trim().toUpperCase(Locale.US);
            final String label = (name != null && !name.trim().isEmpty()) ? name.trim() : cleanMac;
            mainHandler.post(() -> {
                stopMicInternal();
                stopBtScan();
                stopBtDeviceScanInternal();
                if (!hasBlePermissions()) {
                    requestAppPermissions();
                    emitBleState("error", "Allow Bluetooth permission and try again.");
                    return;
                }
                BluetoothManager bm = (BluetoothManager) getSystemService(Context.BLUETOOTH_SERVICE);
                BluetoothAdapter adapter = bm != null ? bm.getAdapter() : null;
                if (adapter == null || !adapter.isEnabled()) {
                    emitBleState("error", "Turn on Bluetooth on your phone first.");
                    return;
                }
                savedBtMac = cleanMac;
                connMode = "bt";
                btRetries = 0;
                prefs.edit().putString(KEY_BT_MAC, cleanMac).putString(KEY_CONN_MODE, "bt").apply();
                if (btTunnel != null && btTunnel.isHealthy() && activeBtPort > 0 && cleanMac.equals(connectedBtMac)) {
                    unbindProcessNetwork();
                    cancelWifiRetry();
                    offlineFallbackShown = false;
                    emitBleState("connected", "Bluetooth tunnel connected to " + label + "!");
                    String base = "http://127.0.0.1:" + activeBtPort + "/phone";
                    String cur = webView != null ? webView.getUrl() : null;
                    if (cur == null || !cur.startsWith(base)) {
                        webView.loadUrl(base + "?t=" + System.currentTimeMillis());
                    }
                    return;
                }
                closeBtTunnel();
                try {
                    emitBleState("connecting", "Connecting to " + label + "...");
                    startTunnelToDevice(adapter.getRemoteDevice(cleanMac));
                } catch (Exception e) {
                    emitBleState("error", "Invalid Bluetooth device: " + e.getMessage());
                }
            });
        }

        @JavascriptInterface
        public void switchToWifiHost(String host) {
            if (host == null || host.trim().isEmpty()) return;
            final String clean = host.trim();
            emitWifiState("checking", "Checking Wi-Fi connection to " + clean + "...");
            new Thread(() -> {
                Network wifiNet = findWifiNetwork();
                boolean ok = false;
                for (int i = 0; i < 3; i++) {
                    if (isPiHttpAlive(clean, wifiNet, 1200)) {
                        ok = true;
                        break;
                    }
                    try { Thread.sleep(350); } catch (InterruptedException ignored) { break; }
                }
                final boolean reachable = ok;
                final Network finalNet = wifiNet;
                mainHandler.post(() -> {
                    if (destroyed) return;
                    if (!reachable) {
                        emitWifiState("unreachable",
                                "Phone can't reach " + clean + " yet. Connect phone to that Wi-Fi first, then tap Use This Wi-Fi.");
                        return;
                    }
                    stopMicInternal();
                    stopBtDeviceScanInternal();
                    cancelWifiRetry();
                    currentHost = clean;
                    connMode = "wifi";
                    prefs.edit().putString(KEY_PI_HOST, clean).putString(KEY_CONN_MODE, "wifi").apply();
                    if (finalNet != null) bindWifiProcessNetwork(finalNet);
                    offlineFallbackShown = false;
                    emitWifiState("connected", "Connected to " + clean + " over Wi-Fi!");
                    webView.loadUrl("http://" + clean + ":" + HTTP_PORT + "/phone?t=" + System.currentTimeMillis());
                    cacheOfflinePhoneUi(clean);
                });
            }, "wifi-switch").start();
        }

        @JavascriptInterface
        public void connectWifi() {
            setConnMode("wifi");
        }

        @JavascriptInterface
        public void rediscoverPi() {
            setConnMode("wifi");
        }

        @JavascriptInterface
        public void setPiHost(String host) {
            switchToWifiHost(host);
        }

        @JavascriptInterface
        public void startNativeGps() {
            mainHandler.post(() -> startNativeGpsInternal());
        }

        @JavascriptInterface
        public void stopNativeGps() {
            mainHandler.post(() -> stopNativeGpsInternal());
        }

        @JavascriptInterface
        public void connect() {
            setConnMode("bt");
        }

        @JavascriptInterface
        public void disconnect() {
            mainHandler.post(() -> {
                btRetries = 0;
                closeBtTunnel();
                emitBleState("disconnected", "Disconnected from Bee-Car.");
            });
        }

        @JavascriptInterface public boolean send(String json) { return false; }
        @JavascriptInterface public boolean startWifiMic() { mainHandler.post(() -> startMicInternal()); return true; }
        @JavascriptInterface public void startBleVoice() { mainHandler.post(() -> startMicInternal()); }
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
                return info.versionName != null ? info.versionName : "1.0";
            } catch (Exception ignored) { return "1.0"; }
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
        cancelWifiRetry();
        unregisterWifiNetworkCallback();
        stopNativeGpsInternal();
        stopMicInternal();
        closeBtTunnel();
        if (webView != null) {
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
