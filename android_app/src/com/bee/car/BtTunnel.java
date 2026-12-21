package com.bee.car;

import android.annotation.SuppressLint;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothSocket;

import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.lang.reflect.Method;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Localhost HTTP proxy over a single multiplexed Bluetooth RFCOMM socket.
 *
 * Exposes an ephemeral 127.0.0.1 port inside the phone so WebView, native 16 kHz mic
 * streaming, compact camera snapshots, and in-app APK updates work over Bluetooth.
 */
public class BtTunnel {
    public static final UUID BEE_SPP_UUID = UUID.fromString("7b3e0001-b3e0-4c6a-9a11-7b3e00010099");
    public static final int DIRECT_CHANNEL = 23;
    public static final int LOCAL_PORT = 18080;

    private static final int FRAME_OPEN = 1;
    private static final int FRAME_DATA = 2;
    private static final int FRAME_CLOSE = 3;
    private static final int FRAME_PING = 4;
    private static final int FRAME_PONG = 5;
    private static final int FRAME_EOF = 6;
    private static final int MAX_FRAME_LEN = 256 * 1024;
    private static final long PING_INTERVAL_MS = 6000L;
    private static final long RX_TIMEOUT_MS = 15000L;

    public interface Listener {
        void onState(String state, String msg);
        void onConnected(String deviceName, String mac, int localPort);
        void onDisconnected(String reason);
    }

    private final Listener listener;
    private volatile boolean closed = false;
    private volatile boolean connected = false;
    private volatile int localPort = 0;
    private volatile long lastRxMs = 0L;
    private volatile boolean pongReceived = false;
    private final Object pongLock = new Object();
    private volatile BluetoothSocket pendingSocket;
    private BluetoothSocket btSocket;
    private DataOutputStream btOut;
    private final Object writeLock = new Object();
    private ServerSocket serverSocket;
    private final AtomicInteger nextStreamId = new AtomicInteger(1);
    private final Map<Integer, Socket> streams = new ConcurrentHashMap<>();

    public BtTunnel(Listener listener) {
        this.listener = listener;
    }

    public int getLocalPort() {
        return localPort;
    }

    public boolean isConnected() {
        return connected && !closed && btSocket != null && btSocket.isConnected() && localPort > 0;
    }

    public boolean isHealthy() {
        return isConnected() && (System.currentTimeMillis() - lastRxMs) < RX_TIMEOUT_MS;
    }

    private static void closeQuiet(BluetoothSocket s) {
        if (s != null) {
            try { s.close(); } catch (Exception ignored) {}
        }
    }

    @SuppressLint("MissingPermission")
    public void connect(final BluetoothDevice device, final BluetoothAdapter adapter) {
        new Thread(() -> {
            String name = "Bee-Car";
            String mac = device.getAddress();
            try {
                if (device.getName() != null && !device.getName().isEmpty()) {
                    name = device.getName();
                }
            } catch (Exception ignored) {}

            try { if (adapter != null) adapter.cancelDiscovery(); } catch (Exception ignored) {}

            listener.onState("connecting", "Opening Bluetooth tunnel to " + name + "...");
            BluetoothSocket sock = null;
            Exception lastErr = null;
            String[] labels = new String[] {
                "sdp-insecure-uuid",
                "direct-insecure-ch23",
                "sdp-secure-uuid",
                "direct-secure-ch23"
            };

            for (int attempt = 0; attempt < 4; attempt++) {
                if (closed) return;
                BluetoothSocket candidate = null;
                try {
                    if (attempt == 0) {
                        candidate = device.createInsecureRfcommSocketToServiceRecord(BEE_SPP_UUID);
                    } else if (attempt == 1) {
                        Method m = device.getClass().getMethod("createInsecureRfcommSocket", int.class);
                        candidate = (BluetoothSocket) m.invoke(device, DIRECT_CHANNEL);
                    } else if (attempt == 2) {
                        candidate = device.createRfcommSocketToServiceRecord(BEE_SPP_UUID);
                    } else {
                        Method m = device.getClass().getMethod("createRfcommSocket", int.class);
                        candidate = (BluetoothSocket) m.invoke(device, DIRECT_CHANNEL);
                    }
                    if (candidate == null) continue;
                    pendingSocket = candidate;
                    if (closed) {
                        pendingSocket = null;
                        closeQuiet(candidate);
                        return;
                    }
                    candidate.connect();
                    pendingSocket = null;
                    if (closed) {
                        closeQuiet(candidate);
                        return;
                    }
                    sock = candidate;
                    lastErr = null;
                    break;
                } catch (Exception e) {
                    pendingSocket = null;
                    lastErr = e;
                    closeQuiet(candidate);
                    if (closed) return;
                    try { Thread.sleep(250); } catch (InterruptedException ignored) { return; }
                }
            }

            if (sock == null) {
                String msg = (lastErr != null && lastErr.getMessage() != null)
                        ? lastErr.getMessage()
                        : ("failed (" + labels[labels.length - 1] + ")");
                closeInternal("BT tunnel failed: " + msg);
                return;
            }

            DataInputStream btIn;
            try {
                btSocket = sock;
                btOut = new DataOutputStream(sock.getOutputStream());
                btIn = new DataInputStream(sock.getInputStream());
            } catch (Exception e) {
                closeQuiet(sock);
                closeInternal("Bluetooth stream open failed.");
                return;
            }

            // Start readLoop and verify live mux peer with a PING/PONG before declaring connected.
            lastRxMs = System.currentTimeMillis();
            synchronized (pongLock) { pongReceived = false; }
            Thread reader = new Thread(() -> readLoop(btIn), "bt-read");
            reader.start();

            if (!sendFrame(FRAME_PING, 0, null, 0)) {
                closeInternal("Bluetooth tunnel failed to send ping.");
                return;
            }
            synchronized (pongLock) {
                long deadline = System.currentTimeMillis() + 3500L;
                while (!pongReceived && !closed) {
                    long wait = deadline - System.currentTimeMillis();
                    if (wait <= 0) break;
                    try { pongLock.wait(wait); } catch (InterruptedException ignored) { break; }
                }
            }
            if (closed) return;
            if (!pongReceived) {
                closeInternal("Bluetooth tunnel did not respond (restart Pi or retry).");
                return;
            }

            try {
                serverSocket = new ServerSocket();
                serverSocket.setReuseAddress(true);
                serverSocket.bind(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 32);
                localPort = serverSocket.getLocalPort();
            } catch (IOException e) {
                closeInternal("Local tunnel port error: " + e.getMessage());
                return;
            }

            if (closed) return;
            connected = true;
            listener.onConnected(name, mac, localPort);

            new Thread(this::acceptLoop, "bt-accept").start();
            new Thread(this::pingLoop, "bt-ping").start();
        }, "bt-connect").start();
    }

    private boolean sendFrame(int type, int sid, byte[] data, int len) {
        synchronized (writeLock) {
            if (closed || btOut == null) return false;
            try {
                btOut.writeByte(type);
                btOut.writeInt(sid);
                btOut.writeInt(len);
                if (len > 0 && data != null) {
                    btOut.write(data, 0, len);
                }
                btOut.flush();
                return true;
            } catch (IOException e) {
                return false;
            }
        }
    }

    private void acceptLoop() {
        while (!closed && serverSocket != null) {
            final Socket local;
            try {
                local = serverSocket.accept();
                local.setTcpNoDelay(true);
            } catch (IOException e) {
                if (!closed) closeInternal("Bluetooth tunnel stopped.");
                return;
            }
            final int sid = nextStreamId.getAndIncrement();
            streams.put(sid, local);
            if (!sendFrame(FRAME_OPEN, sid, null, 0)) {
                closeStream(sid, false);
                continue;
            }
            new Thread(() -> pumpLocalToBt(sid, local), "bt-up-" + sid).start();
        }
    }

    private void pumpLocalToBt(int sid, Socket local) {
        byte[] buf = new byte[8192];
        boolean cleanEof = false;
        try {
            InputStream in = local.getInputStream();
            while (!closed) {
                int n = in.read(buf);
                if (n <= 0) {
                    cleanEof = true;
                    break;
                }
                if (!sendFrame(FRAME_DATA, sid, buf, n)) break;
            }
        } catch (IOException ignored) {
        } finally {
            if (cleanEof && !closed) {
                // Half-close upstream so the HTTP response finishes arriving before closing sid.
                if (!sendFrame(FRAME_EOF, sid, null, 0)) {
                    closeStream(sid, true);
                }
            } else {
                closeStream(sid, true);
            }
        }
    }

    private void readLoop(DataInputStream in) {
        try {
            while (!closed) {
                int type = in.readUnsignedByte();
                int sid = in.readInt();
                int len = in.readInt();
                if (len < 0 || len > MAX_FRAME_LEN) break;
                byte[] payload = len > 0 ? new byte[len] : null;
                if (payload != null) in.readFully(payload);
                lastRxMs = System.currentTimeMillis();

                if (type == FRAME_DATA) {
                    Socket local = streams.get(sid);
                    if (local != null && payload != null) {
                        try {
                            OutputStream out = local.getOutputStream();
                            out.write(payload);
                            out.flush();
                        } catch (IOException e) {
                            closeStream(sid, true);
                        }
                    }
                } else if (type == FRAME_CLOSE) {
                    closeStream(sid, false);
                } else if (type == FRAME_PING) {
                    sendFrame(FRAME_PONG, 0, null, 0);
                } else if (type == FRAME_PONG) {
                    synchronized (pongLock) {
                        pongReceived = true;
                        pongLock.notifyAll();
                    }
                }
            }
        } catch (EOFException ignored) {
        } catch (IOException ignored) {
        } finally {
            closeInternal("Bluetooth tunnel disconnected.");
        }
    }

    private void pingLoop() {
        while (!closed && connected) {
            try {
                Thread.sleep(PING_INTERVAL_MS);
            } catch (InterruptedException e) {
                return;
            }
            if (closed || !connected) return;
            if (System.currentTimeMillis() - lastRxMs > RX_TIMEOUT_MS) {
                closeInternal("Bluetooth connection timed out.");
                return;
            }
            if (!sendFrame(FRAME_PING, 0, null, 0)) {
                closeInternal("Bluetooth connection lost.");
                return;
            }
        }
    }

    private void closeStream(int sid, boolean notifyPeer) {
        Socket s = streams.remove(sid);
        if (s != null) {
            try { s.close(); } catch (Exception ignored) {}
        }
        if (notifyPeer && !closed) {
            sendFrame(FRAME_CLOSE, sid, null, 0);
        }
    }

    public void close() {
        closeInternal(null);
    }

    private void closeInternal(String reason) {
        if (closed) return;
        closed = true;
        connected = false;
        localPort = 0;
        synchronized (pongLock) {
            pongLock.notifyAll();
        }
        BluetoothSocket pend = pendingSocket;
        pendingSocket = null;
        closeQuiet(pend);
        for (Socket s : streams.values()) {
            try { s.close(); } catch (Exception ignored) {}
        }
        streams.clear();
        if (serverSocket != null) {
            try { serverSocket.close(); } catch (Exception ignored) {}
            serverSocket = null;
        }
        synchronized (writeLock) {
            btOut = null;
        }
        if (btSocket != null) {
            closeQuiet(btSocket);
            btSocket = null;
        }
        if (reason != null) {
            listener.onDisconnected(reason);
        }
    }
}
