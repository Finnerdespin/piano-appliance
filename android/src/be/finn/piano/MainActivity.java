package be.finn.piano;

import android.Manifest;
import android.app.Activity;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothManager;
import android.bluetooth.BluetoothSocket;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ListView;
import android.widget.SeekBar;
import android.widget.Spinner;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

/** Piano control over Bluetooth SPP -> the Pi's piano-bt bridge. */
public class MainActivity extends Activity {
    private static final String TAG = "PianoBT";
    private static final UUID SPP_UUID =
            UUID.fromString("00001101-0000-1000-8000-00805f9b34fb");
    private static final int RFCOMM_CHANNEL = 22;

    private final ExecutorService bg = Executors.newSingleThreadExecutor();
    private final Handler ui = new Handler(Looper.getMainLooper());

    private BluetoothAdapter adapter;
    private BluetoothSocket socket;
    private BufferedReader in;
    private BufferedWriter out;
    private BluetoothDevice selectedDevice;
    private String listSignature = "";
    private volatile boolean connected = false;
    private volatile boolean suppressSeek = false;
    private final AtomicBoolean refreshBusy = new AtomicBoolean(false);

    private TextView statusView;
    private TextView songView;
    private TextView stateView;
    private Button connectButton;
    private Button shuffleButton;
    private Button powerButton;
    private SeekBar masterSeek;
    private SeekBar musicSeek;
    private TextView masterLabel;
    private TextView musicLabel;
    private Spinner deviceSpinner;
    private ListView trackList;
    private final List<BluetoothDevice> devices = new ArrayList<>();
    private final List<Integer> trackIds = new ArrayList<>();

    private final Runnable autoRefresh = new Runnable() {
        @Override public void run() {
            if (connected) refreshAll();
            ui.postDelayed(this, 15000);
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        BluetoothManager bm = (BluetoothManager) getSystemService(BLUETOOTH_SERVICE);
        adapter = bm != null ? bm.getAdapter() : null;
        buildUi();
        requestBtPermissions();
        refreshDevices();
        ui.postDelayed(autoRefresh, 5000);
    }

    @Override
    protected void onDestroy() {
        disconnect();
        bg.shutdownNow();
        super.onDestroy();
    }

    // ------------------------------------------------------------------ UI

    private LinearLayout.LayoutParams matchWrap() {
        return new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
    }

    private Button button(String text, View.OnClickListener cb) {
        Button b = new Button(this);
        b.setText(text);
        b.setOnClickListener(cb);
        return b;
    }

    private void buildUi() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(24, 24, 24, 24);

        TextView title = new TextView(this);
        title.setText("Piano");
        title.setTextSize(28);
        root.addView(title, matchWrap());

        statusView = new TextView(this);
        statusView.setText("Not connected. Press 23 on the numpad, pair "
                + "\"Piano\" in Android Bluetooth settings, then Connect.");
        root.addView(statusView, matchWrap());

        deviceSpinner = new Spinner(this);
        root.addView(deviceSpinner, matchWrap());

        LinearLayout row1 = new LinearLayout(this);
        connectButton = button("Connect", v -> toggleConnection());
        Button devicesButton = button("Devices", v -> refreshDevices());
        Button refreshButton = button("Refresh", v -> refreshAll());
        row1.addView(connectButton);
        row1.addView(devicesButton);
        row1.addView(refreshButton);
        root.addView(row1, matchWrap());

        songView = new TextView(this);
        songView.setText("No track selected.");
        songView.setTextSize(18);
        root.addView(songView, matchWrap());

        stateView = new TextView(this);
        root.addView(stateView, matchWrap());

        LinearLayout transport = new LinearLayout(this);
        Button[] tButtons = {
            button("Prev", v -> musicAction("prev")),
            button("Play/Pause", v -> musicAction("play")),
            button("Next", v -> musicAction("next")),
            button("Restart", v -> musicAction("start")),
        };
        for (Button b : tButtons) {
            b.setTextSize(13);
            transport.addView(b, new LinearLayout.LayoutParams(0,
                    ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        }
        shuffleButton = button("Shuffle", v -> musicAction("shuffle"));
        shuffleButton.setTextSize(13);
        transport.addView(shuffleButton, new LinearLayout.LayoutParams(0,
                ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        root.addView(transport, matchWrap());

        masterLabel = new TextView(this);
        masterLabel.setText("Master volume");
        root.addView(masterLabel, matchWrap());
        masterSeek = new SeekBar(this);
        masterSeek.setMax(100);
        masterSeek.setOnSeekBarChangeListener(seekListener(true));
        root.addView(masterSeek, matchWrap());

        musicLabel = new TextView(this);
        musicLabel.setText("Music volume");
        root.addView(musicLabel, matchWrap());
        musicSeek = new SeekBar(this);
        musicSeek.setMax(100);
        musicSeek.setOnSeekBarChangeListener(seekListener(false));
        root.addView(musicSeek, matchWrap());

        LinearLayout row3 = new LinearLayout(this);
        powerButton = button("Power off", v -> bg.execute(() -> {
            JSONObject r = sendRequest(req("cmd", "power", "action", "toggle"));
            ui.post(() -> {
                if (r != null) toast("Power: " + r.optString("power", "?"));
                refreshAll();
            });
        }));
        row3.addView(powerButton);
        row3.addView(button("Restart piano", v -> bg.execute(() -> {
            sendRequest(req("cmd", "service", "action", "restart"));
            ui.post(() -> toast("Piano restarting…"));
        })));
        root.addView(row3, matchWrap());

        TextView tracksTitle = new TextView(this);
        tracksTitle.setText("Tracks (tap to play)");
        root.addView(tracksTitle, matchWrap());

        trackList = new ListView(this);
        trackList.setOnItemClickListener((AdapterView<?> parent, View view,
                                          int pos, long id) -> {
            if (pos < trackIds.size()) {
                int trackId = trackIds.get(pos);
                bg.execute(() -> {
                    sendMusic("select", trackId, null);
                    ui.post(new Runnable() {
                        @Override public void run() { refreshAll(); }
                    });
                });
            }
        });
        LinearLayout.LayoutParams listParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f);
        root.addView(trackList, listParams);

        setContentView(root);
    }

    private SeekBar.OnSeekBarChangeListener seekListener(boolean master) {
        return new SeekBar.OnSeekBarChangeListener() {
            @Override public void onProgressChanged(SeekBar sb, int p, boolean fromUser) {
                if (fromUser) {
                    (master ? masterLabel : musicLabel).setText(
                            (master ? "Master volume " : "Music volume ") + p + "%");
                }
            }
            @Override public void onStartTrackingTouch(SeekBar sb) { }
            @Override public void onStopTrackingTouch(SeekBar sb) {
                if (suppressSeek) return;
                int value = sb.getProgress();
                bg.execute(() -> {
                    try {
                        if (master) {
                            sendRequest(new JSONObject().put("cmd", "config")
                                    .put("sink_volume", value));
                        } else {
                            sendMusic("volume", null, value);
                        }
                    } catch (Exception e) {
                        Log.w(TAG, "volume send failed", e);
                    }
                    ui.post(() -> refreshAll());
                });
            }
        };
    }

    private void setStatus(String text) {
        statusView.setText(text);
    }

    private void toast(String text) {
        Toast.makeText(this, text, Toast.LENGTH_SHORT).show();
    }

    // ------------------------------------------------------------- devices

    private void requestBtPermissions() {
        if (Build.VERSION.SDK_INT >= 31) {
            List<String> wanted = new ArrayList<>();
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)
                    != PackageManager.PERMISSION_GRANTED) {
                wanted.add(Manifest.permission.BLUETOOTH_CONNECT);
            }
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN)
                    != PackageManager.PERMISSION_GRANTED) {
                wanted.add(Manifest.permission.BLUETOOTH_SCAN);
            }
            if (!wanted.isEmpty()) {
                requestPermissions(wanted.toArray(new String[0]), 1);
            }
        }
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        super.onRequestPermissionsResult(code, perms, results);
        refreshDevices();
    }

    private void refreshDevices() {
        if (adapter == null) {
            setStatus("Bluetooth is not available on this phone.");
            return;
        }
        if (Build.VERSION.SDK_INT >= 31
                && checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)
                        != PackageManager.PERMISSION_GRANTED) {
            setStatus("Bluetooth permission needed. Press 23 on the numpad, "
                    + "pair \"Piano\" in Android Bluetooth settings, then Connect.");
            return;
        }
        devices.clear();
        List<String> names = new ArrayList<>();
        try {
            for (BluetoothDevice d : adapter.getBondedDevices()) {
                String name = d.getName() != null ? d.getName() : d.getAddress();
                devices.add(d);
                names.add(name);
            }
        } catch (SecurityException e) {
            Log.w(TAG, "bonded devices denied", e);
        }
        ArrayAdapter<String> ad = new ArrayAdapter<>(this,
                android.R.layout.simple_spinner_dropdown_item, names);
        deviceSpinner.setAdapter(ad);
        int pianoIdx = -1;
        for (int i = 0; i < devices.size(); i++) {
            String n = devices.get(i).getName();
            if (n != null && n.toLowerCase().contains("piano")) { pianoIdx = i; break; }
        }
        if (pianoIdx >= 0) deviceSpinner.setSelection(pianoIdx);
        if (!connected) {
            setStatus(devices.isEmpty()
                    ? "No paired devices. Press 23, then pair \"Piano\" in Bluetooth settings."
                    : "Ready. Select the Piano and press Connect.");
        }
    }

    // ------------------------------------------------------------- connect

    private void toggleConnection() {
        if (connected) {
            bg.execute(this::disconnect);
            return;
        }
        int idx = deviceSpinner.getSelectedItemPosition();
        if (idx < 0 || idx >= devices.size()) {
            toast("No device selected — press Devices first");
            refreshDevices();
            return;
        }
        selectedDevice = devices.get(idx);
        connectButton.setEnabled(false);
        setStatus("Connecting to " + selectedDevice.getName() + "…");
        bg.execute(() -> {
            boolean ok = false;
            try {
                ok = connectSocket(selectedDevice);
            } catch (Exception e) {
                Log.w(TAG, "connect failed", e);
            }
            final boolean success = ok;
            ui.post(() -> {
                connectButton.setEnabled(true);
                connectButton.setText(success ? "Disconnect" : "Connect");
                if (success) {
                    setStatus("Connected to " + selectedDevice.getName());
                    toast("Connected to piano");
                    refreshAll(false);
                } else {
                    setStatus("Connection failed. Is the Pi's Bluetooth on "
                            + "(press 23 on the numpad) and paired?");
                }
            });
        });
    }

    private boolean connectSocket(BluetoothDevice device) throws Exception {
        adapter.cancelDiscovery();
        BluetoothSocket s = null;
        try {
            s = device.createRfcommSocketToServiceRecord(SPP_UUID);
        } catch (Exception e) {
            Log.w(TAG, "SPP UUID socket failed, trying direct channel", e);
        }
        if (s == null) {
            Method m = device.getClass().getMethod("createRfcommSocket", int.class);
            s = (BluetoothSocket) m.invoke(device, RFCOMM_CHANNEL);
        }
        s.connect();
        socket = s;
        in = new BufferedReader(new InputStreamReader(
                s.getInputStream(), StandardCharsets.UTF_8));
        out = new BufferedWriter(new OutputStreamWriter(
                s.getOutputStream(), StandardCharsets.UTF_8));
        connected = true;
        JSONObject ping = sendRequest(new JSONObject().put("cmd", "ping"));
        return ping != null && ping.optBoolean("ok");
    }

    private void disconnect() {
        connected = false;
        refreshBusy.set(false);
        try { if (in != null) in.close(); } catch (Exception ignored) { }
        try { if (out != null) out.close(); } catch (Exception ignored) { }
        try { if (socket != null) socket.close(); } catch (Exception ignored) { }
        in = null;
        out = null;
        socket = null;
        ui.post(() -> {
            connectButton.setText("Connect");
            setStatus("Disconnected.");
        });
    }

    // -------------------------------------------------------------- protocol

    private JSONObject req(String... kv) {
        JSONObject o = new JSONObject();
        try {
            for (int i = 0; i + 1 < kv.length; i += 2) o.put(kv[i], kv[i + 1]);
        } catch (Exception e) {
            Log.w(TAG, "request build failed", e);
        }
        return o;
    }

    private synchronized JSONObject sendRequest(JSONObject req) {
        if (out == null || in == null) return null;
        try {
            out.write(req.toString());
            out.write("\n");
            out.flush();
            String line = in.readLine();
            if (line == null) throw new IOException("connection closed");
            return new JSONObject(line);
        } catch (Exception e) {
            Log.w(TAG, "request failed: " + req, e);
            ui.post(() -> {
                if (connected) {
                    setStatus("Connection lost.");
                    disconnect();
                }
            });
            return null;
        }
    }

    private JSONObject sendMusic(String action, Integer id, Integer value) {
        try {
            JSONObject req = new JSONObject()
                    .put("cmd", "music").put("action", action);
            if (id != null) req.put("id", id.intValue());
            if (value != null) req.put("value", value.intValue());
            return sendRequest(req);
        } catch (Exception e) {
            return null;
        }
    }

    private void musicAction(String action) {
        bg.execute(() -> {
            sendMusic(action, null, null);
            ui.post(this::refreshAll);
        });
    }

    private void refreshAll() {
        refreshAll(true);
    }

    private void refreshAll(boolean light) {
        if (!connected || !refreshBusy.compareAndSet(false, true)) return;
        bg.execute(() -> {
            try {
                JSONObject state = sendRequest(req("cmd", "state"));
                JSONObject musicReq = req("cmd", "music_state");
                if (light) {
                    try { musicReq.put("light", true); } catch (Exception ignored) { }
                }
                JSONObject music = sendRequest(musicReq);
                if (music != null) {
                    final JSONObject s = state;
                    final JSONObject m = music;
                    ui.post(() -> applySnapshots(s, m));
                }
            } finally {
                refreshBusy.set(false);
            }
        });
    }

    private void applySnapshots(JSONObject state, JSONObject music) {
        try {
            String name = music.optString("name", "");
            songView.setText(name.isEmpty() ? "No track selected." : name);
            String mode = music.optBoolean("playing") ? "PLAYING"
                    : (music.optBoolean("paused") ? "PAUSED" : "STOPPED");
            int cur = music.optInt("current", -1);
            JSONArray tracks = music.optJSONArray("tracks");
            int total = tracks != null ? tracks.length()
                    : music.optInt("track_count", 0);
            String upNext = music.optString("up_next_name", "");
            stateView.setText(mode + (cur >= 0 ? " · " + (cur + 1) + "/" + total : "")
                    + (upNext.isEmpty() ? "" : " · up next: " + upNext)
                    + " · shuffle " + (music.optBoolean("shuffle") ? "on" : "off")
                    + " · repeat " + music.optString("repeat", "off"));

            JSONObject cfg = state != null ? state.optJSONObject("config") : null;
            int master = cfg != null ? cfg.optInt("sink_volume", 80) : 80;
            int musicVol = music.optInt("volume", 100);
            suppressSeek = true;
            masterSeek.setProgress(master);
            musicSeek.setProgress(musicVol);
            suppressSeek = false;
            masterLabel.setText("Master volume " + master + "%");
            musicLabel.setText("Music volume " + musicVol + "%");
            shuffleButton.setText(music.optBoolean("shuffle")
                    ? "Shuffle: ON" : "Shuffle");
            if (state != null) {
                boolean off = "off".equals(cfg != null
                        ? cfg.optString("power", "on") : "on");
                powerButton.setText(off ? "Power on" : "Power off");
            }
            updateTrackList(tracks);
        } catch (Exception e) {
            Log.w(TAG, "applySnapshots failed", e);
        }
    }

    private void updateTrackList(JSONArray tracks) {
        if (tracks == null) return;
        StringBuilder sig = new StringBuilder();
        List<String> labels = new ArrayList<>();
        List<Integer> ids = new ArrayList<>();
        for (int i = 0; i < tracks.length(); i++) {
            JSONObject t = tracks.optJSONObject(i);
            if (t == null) continue;
            int id = t.optInt("id", i + 1);
            sig.append(id).append(',');
            ids.add(id);
            String folder = t.optString("folder", "");
            labels.add((folder.isEmpty() ? "" : folder + " / ")
                    + t.optString("name", "?"));
        }
        if (sig.toString().equals(listSignature)) return;
        listSignature = sig.toString();
        trackIds.clear();
        trackIds.addAll(ids);
        ArrayAdapter<String> ad = new ArrayAdapter<>(this,
                android.R.layout.simple_list_item_1, labels);
        trackList.setAdapter(ad);
    }
}
