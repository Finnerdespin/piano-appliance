package be.finn.piano;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothManager;
import android.bluetooth.BluetoothSocket;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.graphics.Typeface;
import android.graphics.drawable.ColorDrawable;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.media.MediaMetadata;
import android.media.session.MediaSession;
import android.media.session.PlaybackState;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.text.Editable;
import android.text.InputType;
import android.text.TextUtils;
import android.text.TextWatcher;
import android.util.Log;
import android.view.Gravity;
import android.view.HapticFeedbackConstants;
import android.view.KeyEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.widget.AdapterView;
import android.widget.BaseAdapter;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.HorizontalScrollView;
import android.widget.LinearLayout;
import android.widget.ListView;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONException;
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
import java.util.Locale;
import java.util.Objects;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Piano remote control over Bluetooth SPP to the Pi's piano-bt bridge.
 * Dark, single-screen control surface: now playing, transport, volumes,
 * power and the music library.
 */
public class MainActivity extends Activity {
    private static final String TAG = "PianoBT";
    private static final UUID SPP_UUID =
            UUID.fromString("00001101-0000-1000-8000-00805f9b34fb");
    private static final int RFCOMM_CHANNEL = 22;
    private static final int PAIR_REQUEST = 7;

    // Media session / notification (framework only, no AndroidX)
    private static final String MEDIA_CHANNEL_ID = "piano_playback";
    private static final int MEDIA_NOTIFICATION_ID = 4101;
    private static final long MEDIA_ACTIONS =
            PlaybackState.ACTION_PLAY | PlaybackState.ACTION_PAUSE
                    | PlaybackState.ACTION_PLAY_PAUSE
                    | PlaybackState.ACTION_SKIP_TO_NEXT
                    | PlaybackState.ACTION_SKIP_TO_PREVIOUS
                    | PlaybackState.ACTION_STOP;

    /** Running instance for the (system-instantiated) media receiver. */
    static MainActivity instance;

    // Palette
    private static final int BG_TOP = 0xFF13151C;
    private static final int BG_BOTTOM = 0xFF090A0D;
    private static final int SURFACE = 0xFF171922;
    private static final int SURFACE_HIGH = 0xFF20232D;
    private static final int STROKE = 0xFF2A2E3A;
    private static final int TEXT = 0xFFF3F1EB;
    private static final int MUTED = 0xFF8B90A0;
    private static final int ACCENT = 0xFFE8B04B;
    private static final int ACCENT_INK = 0xFF17120A;
    private static final int SUCCESS = 0xFF5FD39A;
    private static final int PAUSED_BLUE = 0xFF9FC4FF;

    private final ExecutorService bg = Executors.newSingleThreadExecutor();
    private final Handler ui = new Handler(Looper.getMainLooper());
    private final AtomicBoolean refreshBusy = new AtomicBoolean(false);

    private BluetoothAdapter adapter;
    private BluetoothSocket socket;
    private BufferedReader in;
    private BufferedWriter out;
    private BluetoothDevice selectedDevice;
    private final List<BluetoothDevice> devices = new ArrayList<>();
    private volatile boolean connected = false;
    private volatile boolean connecting = false;
    private boolean autoConnectAttempted = false;
    private boolean receiverRegistered = false;

    // Chrome
    private View statusDot;
    private TextView statusText;
    private TextView connectPill;
    private ScrollView connectScroll;
    private LinearLayout controlPanel;
    private LinearLayout deviceBox;
    private LinearLayout chipRow;

    // Now playing
    private TextView statePill;
    private TextView counterView;
    private TextView songTitle;
    private TextView songFolder;
    private TextView elapsedText;
    private TextView durationText;
    private TextView upNextView;
    private LinearLayout queueLine;
    private TextView queueView;
    private TextView clearQueueButton;
    private ProgressView progressView;
    private IconView playIcon;
    private FrameLayout shuffleButton;
    private IconView shuffleIcon;

    // Mixer and system
    private TextView masterValue;
    private TextView musicValue;
    private SeekBar masterSeek;
    private SeekBar musicSeek;
    private TextView powerButton;
    private boolean suppressSeek = false;
    private int masterVolume = 0;
    private long lastVolumeKeyAt = 0;

    // Instrument presets
    private LinearLayout presetsSection;
    private LinearLayout presetRow;

    // Media session / notification state (kept updated from applyMusic)
    private MediaSession mediaSession;
    private String currentMediaTitle = "";
    private String currentMediaFolder = "";
    private String currentMediaUpNext = "";
    private long lastMediaStateAt = 0;

    // Library
    private TextView libraryCount;
    private EditText searchBox;
    private ListView trackList;
    private TextView emptyView;
    private TrackAdapter trackAdapter;

    // Data
    private final List<Track> allTracks = new ArrayList<>();
    private final List<Track> shownTracks = new ArrayList<>();
    private final List<Playlist> playlists = new ArrayList<>();
    private String playlistsSignature = "";
    private final List<Preset> instrumentPresets = new ArrayList<>();
    private String currentPreset = null;
    private String presetsSignature = "";
    private final List<String> queueNames = new ArrayList<>();
    private String playlist = null;      // null = all tracks
    private String searchQuery = "";
    private Integer currentId = null;
    private int currentIndex = -1;
    private boolean playing = false;
    private boolean paused = false;
    private boolean shuffleOn = false;
    private boolean powerOff = false;
    private int totalTracks = 0;
    private long baseElapsedMs = 0;
    private long baseAt = 0;
    private long lastRefreshAt = 0;
    private int durationMs = 0;

    // ------------------------------------------------------------ lifecycle

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        instance = this;
        getWindow().setStatusBarColor(0xFF0B0C10);
        getWindow().setNavigationBarColor(0xFF0B0C10);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        BluetoothManager bm = (BluetoothManager) getSystemService(BLUETOOTH_SERVICE);
        adapter = bm != null ? bm.getAdapter() : null;

        buildUi();
        requestBtPermissions();
        setupMediaSession();
        refreshDevices();
        ui.postDelayed(this::maybeAutoConnect, 900);
    }

    @Override
    protected void onStart() {
        super.onStart();
        if (!receiverRegistered) {
            IntentFilter filter = new IntentFilter();
            filter.addAction(BluetoothAdapter.ACTION_STATE_CHANGED);
            filter.addAction(BluetoothDevice.ACTION_BOND_STATE_CHANGED);
            registerReceiver(btReceiver, filter);
            receiverRegistered = true;
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (!connected && !connecting) {
            refreshDevices();
            ui.postDelayed(this::maybeAutoConnect, 500);
        } else if (connected) {
            refreshAll(true);
        }
    }

    @Override
    protected void onStop() {
        if (receiverRegistered) {
            try {
                unregisterReceiver(btReceiver);
            } catch (IllegalArgumentException ignored) {
                // already gone
            }
            receiverRegistered = false;
        }
        super.onStop();
    }

    @Override
    protected void onDestroy() {
        releaseMediaSession();
        if (instance == this) instance = null;
        closeLink();
        bg.shutdownNow();
        ui.removeCallbacksAndMessages(null);
        super.onDestroy();
    }

    private final BroadcastReceiver btReceiver = new BroadcastReceiver() {
        @Override public void onReceive(Context context, Intent intent) {
            refreshDevices();
            if (!connected && !connecting) {
                ui.postDelayed(MainActivity.this::maybeAutoConnect, 800);
            }
        }
    };

    // --------------------------------------------------------------- helpers

    private int dpi(float dp) {
        return Math.round(dp * getResources().getDisplayMetrics().density);
    }

    private GradientDrawable rounded(int color, float radiusDp) {
        GradientDrawable g = new GradientDrawable();
        g.setColor(color);
        g.setCornerRadius(dpi(radiusDp));
        return g;
    }

    private GradientDrawable strokeBox(int fill, int stroke, float radiusDp) {
        GradientDrawable g = rounded(fill, radiusDp);
        g.setStroke(dpi(1), stroke);
        return g;
    }

    private GradientDrawable circle(int color) {
        GradientDrawable g = new GradientDrawable();
        g.setShape(GradientDrawable.OVAL);
        g.setColor(color);
        return g;
    }

    private GradientDrawable ring(int color) {
        GradientDrawable g = new GradientDrawable();
        g.setShape(GradientDrawable.OVAL);
        g.setColor(Color.TRANSPARENT);
        g.setStroke(dpi(1.5f), color);
        return g;
    }

    private Drawable pressable(Drawable base) {
        return new RippleDrawable(ColorStateList.valueOf(0x26FFFFFF), base, null);
    }

    private TextView text(String s, float sizeSp, int color, boolean medium) {
        TextView v = new TextView(this);
        v.setText(s);
        v.setTextSize(sizeSp);
        v.setTextColor(color);
        v.setTypeface(Typeface.create(
                medium ? "sans-serif-medium" : "sans-serif", Typeface.NORMAL));
        v.setIncludeFontPadding(false);
        return v;
    }

    private TextView eyebrow(String s) {
        TextView v = text(s, 9.5f, ACCENT, true);
        v.setLetterSpacing(0.22f);
        return v;
    }

    private LinearLayout column() {
        LinearLayout l = new LinearLayout(this);
        l.setOrientation(LinearLayout.VERTICAL);
        return l;
    }

    private LinearLayout row() {
        LinearLayout l = new LinearLayout(this);
        l.setOrientation(LinearLayout.HORIZONTAL);
        l.setGravity(Gravity.CENTER_VERTICAL);
        return l;
    }

    private View spacer() {
        View v = new View(this);
        v.setLayoutParams(new LinearLayout.LayoutParams(0, 1, 1f));
        return v;
    }

    private void add(LinearLayout parent, View child, int width, int height) {
        add(parent, child, width, height, 0, 0, 0, 0);
    }

    private void add(LinearLayout parent, View child, int width, int height,
                     float left, float top, float right, float bottom) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(width, height);
        p.setMargins(dpi(left), dpi(top), dpi(right), dpi(bottom));
        parent.addView(child, p);
    }

    private void haptic(View v) {
        v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
    }

    private void toast(String message) {
        Toast.makeText(this, message, Toast.LENGTH_SHORT).show();
    }

    // -------------------------------------------------------------- build UI

    private void buildUi() {
        LinearLayout root = column();
        root.setBackground(new GradientDrawable(
                GradientDrawable.Orientation.TOP_BOTTOM,
                new int[]{BG_TOP, BG_BOTTOM}));

        root.addView(buildHeader(), new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        View divider = new View(this);
        divider.setBackgroundColor(0xFF1B1E27);
        root.addView(divider, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dpi(1)));

        FrameLayout content = new FrameLayout(this);
        root.addView(content, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        connectScroll = new ScrollView(this);
        connectScroll.setFillViewport(true);
        connectScroll.setClipToPadding(false);
        connectScroll.addView(buildConnectPanel(),
                new ScrollView.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT));

        controlPanel = buildControlPanel();
        content.addView(connectScroll, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        content.addView(controlPanel, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));

        setContentView(root);
        showConnected(false);
    }

    private LinearLayout buildHeader() {
        LinearLayout header = row();
        header.setPadding(dpi(20), dpi(12), dpi(20), dpi(10));

        LinearLayout titles = column();
        titles.setLayoutParams(new LinearLayout.LayoutParams(0,
                ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        TextView wordmark = text("PIANO", 19, TEXT, true);
        wordmark.setLetterSpacing(0.30f);
        titles.addView(wordmark);

        LinearLayout statusRow = row();
        statusDot = new View(this);
        statusDot.setBackground(circle(0xFF5A6070));
        statusRow.addView(statusDot, new LinearLayout.LayoutParams(
                dpi(7), dpi(7)));
        statusText = text("OFFLINE", 9.5f, MUTED, true);
        statusText.setLetterSpacing(0.14f);
        LinearLayout.LayoutParams statusLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        statusLp.setMargins(dpi(7), 0, 0, 0);
        statusRow.addView(statusText, statusLp);
        LinearLayout.LayoutParams titlesLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        titlesLp.setMargins(0, dpi(4), 0, 0);
        titles.addView(statusRow, titlesLp);

        header.addView(titles);

        connectPill = text("CONNECT", 11, ACCENT_INK, true);
        connectPill.setLetterSpacing(0.14f);
        connectPill.setGravity(Gravity.CENTER);
        connectPill.setPadding(dpi(18), dpi(11), dpi(18), dpi(11));
        connectPill.setOnClickListener(v -> {
            haptic(v);
            toggleConnection();
        });
        header.addView(connectPill);
        return header;
    }

    // ------------------------------------------------------------ connect UI

    private LinearLayout buildConnectPanel() {
        LinearLayout panel = column();
        panel.setPadding(dpi(20), dpi(12), dpi(20), dpi(28));

        LinearLayout hero = column();
        GradientDrawable heroBg = new GradientDrawable(
                GradientDrawable.Orientation.TL_BR,
                new int[]{0xFF1D2029, 0xFF141620});
        heroBg.setCornerRadius(dpi(24));
        heroBg.setStroke(dpi(1), 0xFF2B2F3A);
        hero.setBackground(heroBg);
        hero.setPadding(dpi(20), dpi(18), dpi(20), dpi(20));

        LinearLayout heroTop = row();
        heroTop.addView(eyebrow("REMOTE CONTROL"));
        heroTop.addView(spacer());
        TextView keycap = text("23", 15, ACCENT, true);
        keycap.setGravity(Gravity.CENTER);
        keycap.setBackground(strokeBox(0xFF23262F, 0xFF5B4A28, 12));
        heroTop.addView(keycap, new LinearLayout.LayoutParams(dpi(44), dpi(40)));
        hero.addView(heroTop);

        TextView heroTitle = text("Piano,\nfrom your phone.", 25, TEXT, true);
        heroTitle.setLineSpacing(dpi(2), 1f);
        add(hero, heroTitle, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);

        TextView heroBody = text("Unlock the pad and press 23 to switch on "
                + "Bluetooth. Pair \u201cPiano\u201d once, then connect \u2014 now "
                + "playing, transport, volume and power are all here.",
                12.5f, MUTED, false);
        heroBody.setLineSpacing(dpi(3), 1f);
        add(hero, heroBody, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);
        add(panel, hero, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);

        LinearLayout devicesCard = column();
        devicesCard.setBackground(rounded(SURFACE, 20));
        devicesCard.setPadding(dpi(16), dpi(14), dpi(16), dpi(14));
        add(panel, devicesCard, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);

        LinearLayout devicesHead = row();
        devicesHead.addView(eyebrow("PAIRED DEVICES"));
        devicesHead.addView(spacer());
        TextView refresh = text("REFRESH", 9.5f, ACCENT, true);
        refresh.setLetterSpacing(0.14f);
        refresh.setPadding(dpi(8), dpi(4), dpi(8), dpi(4));
        refresh.setOnClickListener(v -> {
            haptic(v);
            refreshDevices();
        });
        devicesHead.addView(refresh);
        devicesCard.addView(devicesHead);

        deviceBox = column();
        add(devicesCard, deviceBox, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);

        TextView connectPrimary = text("CONNECT TO PIANO", 12, ACCENT_INK, true);
        connectPrimary.setLetterSpacing(0.16f);
        connectPrimary.setGravity(Gravity.CENTER);
        connectPrimary.setBackground(pressable(rounded(ACCENT, 16)));
        connectPrimary.setOnClickListener(v -> {
            haptic(v);
            toggleConnection();
        });
        add(panel, connectPrimary, ViewGroup.LayoutParams.MATCH_PARENT,
                dpi(54), 0, 18, 0, 0);

        TextView hint = text("The pad's key 23 also turns Bluetooth off again.",
                11, MUTED, false);
        hint.setGravity(Gravity.CENTER);
        add(panel, hint, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);
        return panel;
    }

    private void renderDevices() {
        if (deviceBox == null) return;
        deviceBox.removeAllViews();
        if (devices.isEmpty()) {
            TextView empty = text(hasBtPermission()
                    ? "Nothing paired yet. Pair \u201cPiano\u201d in Android "
                      + "Bluetooth settings, then refresh."
                    : "Bluetooth access is needed to list paired devices.",
                    12, MUTED, false);
            empty.setLineSpacing(dpi(2), 1f);
            add(deviceBox, empty, ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT, 0, 2, 0, 6);

            TextView open = text("OPEN BLUETOOTH SETTINGS", 10, ACCENT, true);
            open.setLetterSpacing(0.12f);
            open.setPadding(dpi(2), dpi(8), dpi(2), dpi(6));
            open.setOnClickListener(v -> {
                haptic(v);
                openBluetoothSettings();
            });
            deviceBox.addView(open);
            return;
        }

        for (BluetoothDevice device : devices) {
            boolean selected = selectedDevice != null
                    && device.getAddress().equals(selectedDevice.getAddress());
            LinearLayout deviceRow = row();
            deviceRow.setBackground(pressable(selected
                    ? strokeBox(0x1FE8B04B, ACCENT, 14)
                    : rounded(SURFACE_HIGH, 14)));
            deviceRow.setPadding(dpi(14), dpi(11), dpi(14), dpi(11));

            LinearLayout names = column();
            names.setLayoutParams(new LinearLayout.LayoutParams(0,
                    ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
            TextView name = text(deviceName(device), 13.5f,
                    selected ? TEXT : 0xFFCFD3DE, true);
            name.setMaxLines(1);
            TextView address = text(device.getAddress(), 9.5f, MUTED, false);
            address.setLetterSpacing(0.08f);
            names.addView(name);
            LinearLayout.LayoutParams addressLp = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT);
            addressLp.setMargins(0, dpi(3), 0, 0);
            names.addView(address, addressLp);
            deviceRow.addView(names);

            View dot = new View(this);
            dot.setBackground(selected ? circle(ACCENT) : ring(0xFF454B5A));
            deviceRow.addView(dot, new LinearLayout.LayoutParams(dpi(12), dpi(12)));

            deviceRow.setOnClickListener(v -> {
                haptic(v);
                selectedDevice = device;
                renderDevices();
                updateChrome();
            });
            add(deviceBox, deviceRow, ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 0, 8);
        }
    }

    // ------------------------------------------------------------ control UI

    private LinearLayout buildControlPanel() {
        LinearLayout panel = column();
        panel.setPadding(dpi(20), dpi(2), dpi(20), 0);

        LinearLayout card = column();
        card.setBackground(rounded(SURFACE, 22));
        card.setPadding(dpi(18), dpi(16), dpi(18), dpi(14));

        LinearLayout top = row();
        statePill = text("STOPPED", 9.5f, MUTED, true);
        statePill.setLetterSpacing(0.18f);
        statePill.setGravity(Gravity.CENTER);
        statePill.setPadding(dpi(9), dpi(4), dpi(9), dpi(4));
        statePill.setBackground(rounded(0x14FFFFFF, 8));
        top.addView(statePill);
        top.addView(spacer());
        counterView = text("0 TRACKS", 10, MUTED, true);
        counterView.setLetterSpacing(0.08f);
        top.addView(counterView);
        card.addView(top);

        songTitle = text("Nothing playing", 20, MUTED, true);
        songTitle.setMaxLines(2);
        songTitle.setEllipsize(TextUtils.TruncateAt.END);
        songTitle.setLineSpacing(dpi(2), 1f);
        add(card, songTitle, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);

        songFolder = text("", 11, MUTED, false);
        songFolder.setMaxLines(1);
        songFolder.setEllipsize(TextUtils.TruncateAt.END);
        add(card, songFolder, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 4, 0, 0);

        progressView = new ProgressView(this);
        progressView.setOnSeekFraction(f -> {
            if (durationMs <= 0) return;
            long sec = Math.max(0, Math.min(durationMs / 1000L, Math.round((durationMs / 1000.0) * f)));
            bg.execute(() -> {
                JSONObject snap = sendMusic("seek", null, (int) sec);
                if (snap != null) ui.post(() -> applyMusic(snap));
            });
        });
        // the view itself is taller than the visible track so it is easy
        // to hit with a thumb; onDraw keeps the gold line thin
        add(card, progressView, ViewGroup.LayoutParams.MATCH_PARENT,
                dpi(24), 0, 2, 0, 0);

        LinearLayout times = row();
        elapsedText = text("0:00", 10, MUTED, true);
        durationText = text("--:--", 10, MUTED, true);
        times.addView(elapsedText);
        times.addView(spacer());
        times.addView(durationText);
        add(card, times, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 7, 0, 0);

        upNextView = text("", 10, MUTED, false);
        upNextView.setLetterSpacing(0.05f);
        upNextView.setMaxLines(1);
        upNextView.setEllipsize(TextUtils.TruncateAt.END);
        add(card, upNextView, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 7, 0, 0);

        queueLine = row();
        queueView = text("", 10, MUTED, false);
        queueView.setLetterSpacing(0.05f);
        queueView.setMaxLines(1);
        queueView.setEllipsize(TextUtils.TruncateAt.END);
        LinearLayout.LayoutParams queueViewLp = new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        queueViewLp.setMargins(0, 0, dpi(8), 0);
        queueLine.addView(queueView, queueViewLp);
        clearQueueButton = text("Clear", 10, ACCENT, true);
        clearQueueButton.setLetterSpacing(0.08f);
        clearQueueButton.setGravity(Gravity.CENTER);
        clearQueueButton.setPadding(dpi(8), dpi(4), dpi(8), dpi(4));
        clearQueueButton.setBackground(pressable(
                strokeBox(0x00000000, STROKE, 10)));
        clearQueueButton.setOnClickListener(v -> {
            haptic(v);
            clearQueue();
        });
        queueLine.addView(clearQueueButton);
        queueLine.setVisibility(View.GONE);
        add(card, queueLine, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 7, 0, 0);

        panel.addView(card, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));

        LinearLayout transport = row();
        transport.setGravity(Gravity.CENTER);
        add(panel, transport, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);

        add(transport, iconButton(IconView.RESTART, 44, false,
                v -> musicAction("start")), dpi(44), dpi(44), 0, 0, 12, 0);
        add(transport, iconButton(IconView.PREV, 54, false,
                v -> musicAction("prev")), dpi(54), dpi(54), 0, 0, 12, 0);

        FrameLayout playButton = new FrameLayout(this);
        playButton.setBackground(pressable(circle(ACCENT)));
        playIcon = new IconView(this);
        playIcon.set(IconView.PLAY, ACCENT_INK);
        playButton.addView(playIcon, new FrameLayout.LayoutParams(
                dpi(30), dpi(30), Gravity.CENTER));
        playButton.setOnClickListener(v -> {
            haptic(v);
            musicAction("play");
        });
        add(transport, playButton, dpi(72), dpi(72), 0, 0, 12, 0);

        add(transport, iconButton(IconView.NEXT, 54, false,
                v -> musicAction("next")), dpi(54), dpi(54), 0, 0, 12, 0);

        shuffleButton = new FrameLayout(this);
        shuffleButton.setBackground(pressable(circle(SURFACE_HIGH)));
        shuffleIcon = new IconView(this);
        shuffleIcon.set(IconView.SHUFFLE, MUTED);
        shuffleButton.addView(shuffleIcon, new FrameLayout.LayoutParams(
                dpi(20), dpi(20), Gravity.CENTER));
        shuffleButton.setOnClickListener(v -> {
            haptic(v);
            musicAction("shuffle");
        });
        add(transport, shuffleButton, dpi(44), dpi(44));

        presetsSection = column();
        presetsSection.setBackground(rounded(SURFACE, 20));
        presetsSection.setPadding(dpi(16), dpi(12), dpi(16), dpi(12));
        presetsSection.setVisibility(View.GONE);
        LinearLayout presetsHead = row();
        presetsHead.addView(eyebrow("INSTRUMENT"));
        presetsHead.addView(spacer());
        presetsSection.addView(presetsHead);
        HorizontalScrollView presetsScroll = new HorizontalScrollView(this);
        presetsScroll.setHorizontalScrollBarEnabled(false);
        presetsScroll.setClipToPadding(false);
        presetRow = row();
        presetsScroll.addView(presetRow, new HorizontalScrollView.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        add(presetsSection, presetsScroll, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        add(panel, presetsSection, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);

        LinearLayout volume = column();
        volume.setBackground(rounded(SURFACE, 20));
        volume.setPadding(dpi(16), dpi(6), dpi(16), dpi(8));
        add(panel, volume, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);

        volume.addView(volumeRow("MASTER", true));
        View separator = new View(this);
        separator.setBackgroundColor(0xFF232733);
        add(volume, separator, ViewGroup.LayoutParams.MATCH_PARENT,
                dpi(1), 0, 2, 0, 2);
        volume.addView(volumeRow("MUSIC", false));

        LinearLayout system = row();
        powerButton = text("POWER OFF", 10.5f, MUTED, true);
        powerButton.setLetterSpacing(0.14f);
        powerButton.setGravity(Gravity.CENTER);
        powerButton.setBackground(pressable(strokeBox(0x00000000, STROKE, 14)));
        powerButton.setOnClickListener(v -> {
            haptic(v);
            onPowerClick();
        });
        LinearLayout.LayoutParams powerLp = new LinearLayout.LayoutParams(
                0, dpi(46), 1f);
        powerLp.setMargins(0, 0, dpi(8), 0);
        system.addView(powerButton, powerLp);

        TextView restart = text("RESTART PIANO", 10.5f, MUTED, true);
        restart.setLetterSpacing(0.14f);
        restart.setGravity(Gravity.CENTER);
        restart.setBackground(pressable(strokeBox(0x00000000, STROKE, 14)));
        restart.setOnClickListener(v -> {
            haptic(v);
            onRestartClick();
        });
        system.addView(restart, new LinearLayout.LayoutParams(0, dpi(46), 1f));
        add(panel, system, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);

        LinearLayout libraryHead = row();
        libraryHead.addView(eyebrow("LIBRARY"));
        libraryHead.addView(spacer());
        libraryCount = text("0 tracks", 10.5f, MUTED, false);
        libraryHead.addView(libraryCount);
        add(libraryHead, iconButton(IconView.REFRESH, 32, false,
                v -> refreshAll(false)), dpi(32), dpi(32), 8, 0, 0, 0);
        add(panel, libraryHead, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);

        FrameLayout searchWrap = new FrameLayout(this);
        searchWrap.setBackground(rounded(SURFACE_HIGH, 14));
        searchBox = new EditText(this);
        searchBox.setHint("Search tracks");
        searchBox.setHintTextColor(0xFF6F7484);
        searchBox.setTextColor(TEXT);
        searchBox.setTextSize(13.5f);
        searchBox.setSingleLine(true);
        searchBox.setInputType(InputType.TYPE_CLASS_TEXT);
        searchBox.setBackground(null);
        searchBox.setPadding(dpi(14), dpi(11), dpi(14), dpi(11));
        searchBox.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int a, int b, int c) { }
            @Override public void onTextChanged(CharSequence s, int a, int b, int c) { }
            @Override public void afterTextChanged(Editable s) {
                searchQuery = s.toString();
                rebuildShown();
                scrollLibraryTop();
            }
        });
        searchWrap.addView(searchBox, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        add(panel, searchWrap, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);

        HorizontalScrollView chipsScroll = new HorizontalScrollView(this);
        chipsScroll.setHorizontalScrollBarEnabled(false);
        chipsScroll.setClipToPadding(false);
        chipRow = row();
        chipsScroll.addView(chipRow, new HorizontalScrollView.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        add(panel, chipsScroll, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);

        FrameLayout listWrap = new FrameLayout(this);
        LinearLayout.LayoutParams listLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f);
        listLp.setMargins(0, dpi(6), 0, 0);
        panel.addView(listWrap, listLp);

        trackList = new ListView(this);
        trackList.setDivider(new ColorDrawable(0x14FFFFFF));
        trackList.setDividerHeight(dpi(1));
        trackList.setSelector(new ColorDrawable(0x12FFFFFF));
        trackList.setCacheColorHint(Color.TRANSPARENT);
        trackList.setVerticalScrollBarEnabled(false);
        trackList.setClipToPadding(false);
        trackList.setPadding(0, 0, 0, dpi(16));
        trackAdapter = new TrackAdapter();
        trackList.setAdapter(trackAdapter);
        trackList.setOnItemClickListener((parent, view, position, id) -> {
            haptic(view);
            if (position >= 0 && position < shownTracks.size()) {
                selectTrack(shownTracks.get(position));
            }
        });

        emptyView = text("No tracks match.", 13, MUTED, false);
        emptyView.setGravity(Gravity.CENTER);
        emptyView.setVisibility(View.GONE);

        listWrap.addView(trackList, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        FrameLayout.LayoutParams emptyLp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT);
        emptyLp.gravity = Gravity.CENTER;
        listWrap.addView(emptyView, emptyLp);
        trackList.setEmptyView(emptyView);
        return panel;
    }

    private LinearLayout volumeRow(String label, boolean master) {
        LinearLayout row = row();
        TextView name = text(label, 9.5f, MUTED, true);
        name.setLetterSpacing(0.16f);
        row.addView(name, new LinearLayout.LayoutParams(dpi(64),
                ViewGroup.LayoutParams.WRAP_CONTENT));

        SeekBar seek = new SeekBar(this);
        seek.setMax(100);
        seek.setSplitTrack(false);
        seek.setPadding(dpi(4), 0, dpi(4), 0);
        seek.setProgressTintList(ColorStateList.valueOf(ACCENT));
        seek.setThumbTintList(ColorStateList.valueOf(ACCENT));
        seek.setProgressBackgroundTintList(ColorStateList.valueOf(0xFF2B2F3A));
        seek.setOnSeekBarChangeListener(seekListener(master));
        LinearLayout.LayoutParams seekLp = new LinearLayout.LayoutParams(
                0, dpi(38), 1f);
        seekLp.setMargins(dpi(8), 0, dpi(8), 0);
        row.addView(seek, seekLp);

        TextView value = text("0%", 11.5f, ACCENT, true);
        value.setGravity(Gravity.END);
        row.addView(value, new LinearLayout.LayoutParams(dpi(40),
                ViewGroup.LayoutParams.WRAP_CONTENT));

        if (master) {
            masterSeek = seek;
            masterValue = value;
        } else {
            musicSeek = seek;
            musicValue = value;
        }
        return row;
    }

    private FrameLayout iconButton(int kind, float sizeDp, boolean primary,
                                   View.OnClickListener action) {
        FrameLayout frame = new FrameLayout(this);
        frame.setBackground(pressable(circle(primary ? ACCENT : SURFACE_HIGH)));
        IconView icon = new IconView(this);
        icon.set(kind, primary ? ACCENT_INK : TEXT);
        int iconSize = dpi(sizeDp * 0.40f);
        frame.addView(icon, new FrameLayout.LayoutParams(
                iconSize, iconSize, Gravity.CENTER));
        frame.setOnClickListener(v -> {
            haptic(v);
            action.onClick(v);
        });
        frame.setLayoutParams(new LinearLayout.LayoutParams(
                dpi(sizeDp), dpi(sizeDp)));
        return frame;
    }

    private SeekBar.OnSeekBarChangeListener seekListener(boolean master) {
        return new SeekBar.OnSeekBarChangeListener() {
            @Override public void onProgressChanged(SeekBar sb, int value,
                                                    boolean fromUser) {
                if (fromUser) {
                    (master ? masterValue : musicValue).setText(value + "%");
                }
            }
            @Override public void onStartTrackingTouch(SeekBar sb) { }
            @Override public void onStopTrackingTouch(SeekBar sb) {
                if (suppressSeek) return;
                final int value = sb.getProgress();
                if (master) masterVolume = value;
                (master ? masterValue : musicValue).setText(value + "%");
                bg.execute(() -> {
                    if (master) {
                        try {
                            sendRequest(new JSONObject()
                                    .put("cmd", "config")
                                    .put("sink_volume", value));
                        } catch (JSONException ignored) {
                            // value is always valid
                        }
                    } else {
                        JSONObject snap = sendMusic("volume", null, value);
                        if (snap != null) ui.post(() -> applyMusic(snap));
                    }
                });
            }
        };
    }

    private void styleStatePill(String mode) {
        int background;
        int foreground;
        if ("PLAYING".equals(mode)) {
            background = 0x1FE8B04B;
            foreground = ACCENT;
        } else if ("PAUSED".equals(mode)) {
            background = 0x1F8FB8FF;
            foreground = PAUSED_BLUE;
        } else {
            background = 0x14FFFFFF;
            foreground = MUTED;
        }
        statePill.setText(mode);
        statePill.setTextColor(foreground);
        statePill.setBackground(rounded(background, 8));
    }

    private void setShuffleUi(boolean on) {
        shuffleOn = on;
        if (shuffleIcon == null) return;
        shuffleIcon.set(IconView.SHUFFLE, on ? ACCENT : MUTED);
        shuffleButton.setBackground(pressable(
                circle(on ? 0x2EE8B04B : SURFACE_HIGH)));
    }

    private void updatePlayIcon() {
        if (playIcon != null) {
            playIcon.set(playing ? IconView.PAUSE : IconView.PLAY, ACCENT_INK);
        }
    }

    private void setPowerUi(boolean off) {
        powerOff = off;
        if (powerButton == null) return;
        powerButton.setText(off ? "POWER ON" : "POWER OFF");
        powerButton.setTextColor(off ? ACCENT : MUTED);
        powerButton.setBackground(pressable(off
                ? strokeBox(0x1FE8B04B, ACCENT, 14)
                : strokeBox(0x00000000, STROKE, 14)));
    }

    private void updateProgress() {
        if (progressView == null) return;
        long elapsed = baseElapsedMs
                + (playing ? SystemClock.elapsedRealtime() - baseAt : 0);
        if (durationMs > 0 && elapsed > durationMs) elapsed = durationMs;
        if (!progressView.dragging) {
            progressView.setFraction(durationMs > 0
                    ? (float) elapsed / durationMs : 0f);
        }
        elapsedText.setText(formatTime(elapsed));
        durationText.setText(durationMs > 0 ? formatTime(durationMs) : "--:--");
    }

    private String formatTime(long ms) {
        long total = Math.max(0, ms) / 1000;
        long hours = total / 3600;
        long minutes = (total % 3600) / 60;
        long seconds = total % 60;
        return hours > 0
                ? String.format(Locale.ROOT, "%d:%02d:%02d",
                        hours, minutes, seconds)
                : String.format(Locale.ROOT, "%d:%02d", minutes, seconds);
    }

    private final Runnable ticker = new Runnable() {
        @Override public void run() {
            if (!connected) return;
            updateProgress();
            long now = SystemClock.elapsedRealtime();
            if (now - lastMediaStateAt >= 1000) publishPlaybackState();
            if (now - lastRefreshAt > 15000) {
                lastRefreshAt = now;
                refreshAll(true);
            }
            ui.postDelayed(this, 500);
        }
    };

    // ---------------------------------------------------------- media session

    private void setupMediaSession() {
        try {
            if (Build.VERSION.SDK_INT >= 26) {
                NotificationManager nm = (NotificationManager)
                        getSystemService(NOTIFICATION_SERVICE);
                if (nm != null) {
                    nm.createNotificationChannel(new NotificationChannel(
                            MEDIA_CHANNEL_ID, "Playback controls",
                            NotificationManager.IMPORTANCE_LOW));
                }
            }
            mediaSession = new MediaSession(this, TAG);
            mediaSession.setFlags(MediaSession.FLAG_HANDLES_MEDIA_BUTTONS
                    | MediaSession.FLAG_HANDLES_TRANSPORT_CONTROLS);
            mediaSession.setCallback(new MediaSession.Callback() {
                @Override public void onPlay() {
                    try {
                        if (!playing) musicAction("play");
                    } catch (Exception ignored) { }
                }
                @Override public void onPause() {
                    try {
                        // the server's "play" action toggles pause
                        if (playing) musicAction("play");
                    } catch (Exception ignored) { }
                }
                @Override public void onSkipToNext() {
                    try { musicAction("next"); } catch (Exception ignored) { }
                }
                @Override public void onSkipToPrevious() {
                    try { musicAction("prev"); } catch (Exception ignored) { }
                }
                @Override public void onStop() {
                    try { musicAction("stop"); } catch (Exception ignored) { }
                }
            });
            mediaSession.setActive(true);
            publishPlaybackState();
        } catch (Exception e) {
            Log.w(TAG, "media session setup failed", e);
            try {
                if (mediaSession != null) mediaSession.release();
            } catch (Exception ignored) { }
            mediaSession = null;
        }
    }

    private void releaseMediaSession() {
        cancelMediaNotification();
        try {
            if (mediaSession != null) {
                mediaSession.setActive(false);
                mediaSession.release();
            }
        } catch (Exception ignored) { }
        mediaSession = null;
    }

    private void hideMediaControls() {
        cancelMediaNotification();
        try {
            if (mediaSession != null) {
                long now = SystemClock.elapsedRealtime();
                mediaSession.setPlaybackState(new PlaybackState.Builder()
                        .setActions(MEDIA_ACTIONS)
                        .setState(PlaybackState.STATE_STOPPED, 0, 0f, now)
                        .build());
                mediaSession.setMetadata(null);
            }
        } catch (Exception ignored) { }
    }

    /** A track is loaded while the server reports it playing or paused. */
    private boolean hasLoadedTrack() {
        return playing || paused;
    }

    private long currentPositionMs() {
        long elapsed = baseElapsedMs
                + (playing ? SystemClock.elapsedRealtime() - baseAt : 0);
        if (durationMs > 0 && elapsed > durationMs) elapsed = durationMs;
        return Math.max(0, elapsed);
    }

    private void publishPlaybackState() {
        try {
            if (mediaSession == null) return;
            long now = SystemClock.elapsedRealtime();
            lastMediaStateAt = now;
            int state = playing ? PlaybackState.STATE_PLAYING
                    : paused ? PlaybackState.STATE_PAUSED
                    : PlaybackState.STATE_STOPPED;
            mediaSession.setPlaybackState(new PlaybackState.Builder()
                    .setActions(MEDIA_ACTIONS)
                    .setState(state, currentPositionMs(),
                            playing ? 1.0f : 0f, now)
                    .build());
        } catch (Exception e) {
            Log.w(TAG, "media playback state publish failed", e);
        }
    }

    private void updateMediaMetadata() {
        try {
            if (mediaSession == null) return;
            if (!hasLoadedTrack()) {
                mediaSession.setMetadata(null);
                return;
            }
            MediaMetadata.Builder meta = new MediaMetadata.Builder();
            if (!currentMediaTitle.isEmpty()) {
                meta.putString(MediaMetadata.METADATA_KEY_TITLE,
                        currentMediaTitle);
                meta.putString(MediaMetadata.METADATA_KEY_DISPLAY_TITLE,
                        currentMediaTitle);
            }
            meta.putString(MediaMetadata.METADATA_KEY_ALBUM,
                    currentMediaFolder.isEmpty()
                            ? "Top level" : currentMediaFolder);
            if (durationMs > 0) {
                meta.putLong(MediaMetadata.METADATA_KEY_DURATION,
                        durationMs);
            }
            mediaSession.setMetadata(meta.build());
        } catch (Exception e) {
            Log.w(TAG, "media metadata update failed", e);
        }
    }

    private void updateMediaSessionAndNotification() {
        publishPlaybackState();
        updateMediaMetadata();
        updateMediaNotification();
    }

    private void updateMediaNotification() {
        try {
            if (mediaSession == null) return;
            if (!connected || !hasLoadedTrack()) {
                cancelMediaNotification();
                return;
            }
            NotificationManager nm = (NotificationManager)
                    getSystemService(NOTIFICATION_SERVICE);
            if (nm == null) return;
            String title = currentMediaTitle.isEmpty()
                    ? "Piano" : currentMediaTitle;
            String body = !currentMediaFolder.isEmpty()
                    ? currentMediaFolder
                    : !currentMediaUpNext.isEmpty()
                            ? "Up next: " + currentMediaUpNext
                            : "Top level";
            Notification.Action prev = new Notification.Action.Builder(
                    android.R.drawable.ic_media_previous, "Previous",
                    mediaPendingIntent(MediaActionReceiver.ACTION_PREV, 0))
                    .build();
            Notification.Action playPause = new Notification.Action.Builder(
                    playing ? android.R.drawable.ic_media_pause
                            : android.R.drawable.ic_media_play,
                    playing ? "Pause" : "Play",
                    mediaPendingIntent(
                            MediaActionReceiver.ACTION_PLAY_PAUSE, 1))
                    .build();
            Notification.Action next = new Notification.Action.Builder(
                    android.R.drawable.ic_media_next, "Next",
                    mediaPendingIntent(MediaActionReceiver.ACTION_NEXT, 2))
                    .build();
            Notification notification = new Notification.Builder(
                    this, MEDIA_CHANNEL_ID)
                    .setSmallIcon(statPianoIcon())
                    .setContentTitle(title)
                    .setContentText(body)
                    .setVisibility(Notification.VISIBILITY_PUBLIC)
                    .setCategory(Notification.CATEGORY_TRANSPORT)
                    .setOngoing(playing)
                    .setShowWhen(false)
                    .setContentIntent(openAppPendingIntent())
                    .addAction(prev)
                    .addAction(playPause)
                    .addAction(next)
                    .setStyle(new Notification.MediaStyle()
                            .setMediaSession(mediaSession.getSessionToken())
                            .setShowActionsInCompactView(0, 1, 2))
                    .build();
            nm.notify(MEDIA_NOTIFICATION_ID, notification);
        } catch (Exception e) {
            Log.w(TAG, "media notification update failed", e);
        }
    }

    private void cancelMediaNotification() {
        try {
            NotificationManager nm = (NotificationManager)
                    getSystemService(NOTIFICATION_SERVICE);
            if (nm != null) nm.cancel(MEDIA_NOTIFICATION_ID);
        } catch (Exception ignored) { }
    }

    /**
     * Small-icon resource id without an {@code R} reference: build.sh runs
     * javac before aapt2 generates R, so resolve the drawable by name.
     */
    private int statPianoIcon() {
        try {
            int res = getResources().getIdentifier(
                    "ic_stat_piano", "drawable", getPackageName());
            return res != 0 ? res : android.R.drawable.ic_media_play;
        } catch (Exception e) {
            return android.R.drawable.ic_media_play;
        }
    }

    private PendingIntent mediaPendingIntent(String action, int requestCode) {
        try {
            Intent intent = new Intent(this, MediaActionReceiver.class);
            intent.setAction(action);
            return PendingIntent.getBroadcast(this, requestCode, intent,
                    PendingIntent.FLAG_UPDATE_CURRENT
                            | PendingIntent.FLAG_IMMUTABLE);
        } catch (Exception e) {
            Log.w(TAG, "media pending intent failed", e);
            return null;
        }
    }

    private PendingIntent openAppPendingIntent() {
        try {
            Intent intent = new Intent(this, MainActivity.class);
            intent.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                    | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            return PendingIntent.getActivity(this, 3, intent,
                    PendingIntent.FLAG_UPDATE_CURRENT
                            | PendingIntent.FLAG_IMMUTABLE);
        } catch (Exception e) {
            return null;
        }
    }

    /** Entry point for {@link MediaActionReceiver} (notification actions). */
    void handleMediaAction(String action) {
        try {
            if (action == null || !connected) return;
            if (MediaActionReceiver.ACTION_PREV.equals(action)) {
                musicAction("prev");
            } else if (MediaActionReceiver.ACTION_NEXT.equals(action)) {
                musicAction("next");
            } else if (MediaActionReceiver.ACTION_PLAY_PAUSE.equals(action)) {
                musicAction("play"); // server toggles play/pause
            } else if (MediaActionReceiver.ACTION_STOP.equals(action)) {
                musicAction("stop");
            }
        } catch (Exception ignored) { }
    }

    // Phone volume keys drive the Pi's master volume while connected.
    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if ((keyCode == KeyEvent.KEYCODE_VOLUME_UP
                || keyCode == KeyEvent.KEYCODE_VOLUME_DOWN) && connected) {
            long now = SystemClock.uptimeMillis();
            if (now - lastVolumeKeyAt >= 180) {
                lastVolumeKeyAt = now;
                int base = masterVolume;
                if (masterSeek != null && !masterSeek.isPressed()) {
                    base = masterSeek.getProgress();
                }
                int delta = keyCode == KeyEvent.KEYCODE_VOLUME_UP ? 5 : -5;
                final int next = Math.max(0, Math.min(100, base + delta));
                masterVolume = next;
                if (masterSeek != null) {
                    suppressSeek = true;
                    masterSeek.setProgress(next);
                    suppressSeek = false;
                }
                if (masterValue != null) masterValue.setText(next + "%");
                try {
                    bg.execute(() -> {
                        try {
                            sendRequest(new JSONObject()
                                    .put("cmd", "config")
                                    .put("sink_volume", next));
                        } catch (JSONException ignored) {
                            // value is always valid
                        }
                    });
                } catch (Exception ignored) { }
            }
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }

    // --------------------------------------------------------- state updates

    private void applyState(JSONObject state) {
        if (state == null || state.has("error")) return;
        applyInstrumentData(state);
        JSONObject config = state.optJSONObject("config");
        if (config == null) return;
        int sink = config.has("sink_volume") && !config.isNull("sink_volume")
                ? config.optInt("sink_volume", masterSeek.getProgress())
                : config.optInt("volume", masterSeek.getProgress());
        masterVolume = Math.max(0, Math.min(100, sink));
        if (!masterSeek.isPressed()) {
            suppressSeek = true;
            masterSeek.setProgress(sink);
            suppressSeek = false;
            masterValue.setText(sink + "%");
        }
        setPowerUi("off".equals(config.optString("power", "on")));
    }

    private void applyMusic(JSONObject music) {
        if (music == null) return;
        if (music.has("error")) {
            toast(music.optString("error"));
            return;
        }

        JSONArray tracks = music.optJSONArray("tracks");
        if (tracks != null) {
            rebuildTracks(tracks);
        } else if (music.has("track_count")) {
            totalTracks = music.optInt("track_count", totalTracks);
        }

        currentIndex = music.optInt("current", -1);
        if (currentIndex >= 0 && currentIndex < allTracks.size()) {
            currentId = allTracks.get(currentIndex).id;
        } else if (currentIndex < 0) {
            currentId = null;
        }

        playing = music.optBoolean("playing", playing);
        paused = music.optBoolean("paused", paused);

        String name = music.isNull("name") ? "" : music.optString("name", "");
        name = displayName(name);
        boolean hasSong = !name.isEmpty();
        songTitle.setText(hasSong ? name : "Nothing playing");
        songTitle.setTextColor(hasSong ? TEXT : MUTED);

        String folder = "";
        if (currentIndex >= 0 && currentIndex < allTracks.size()) {
            folder = allTracks.get(currentIndex).folder;
        }
        songFolder.setText(folder.isEmpty() ? "Top level" : folder);
        songFolder.setVisibility(hasSong ? View.VISIBLE : View.GONE);

        styleStatePill(playing ? "PLAYING" : paused ? "PAUSED" : "STOPPED");
        updatePlayIcon();

        if (currentIndex >= 0 && totalTracks > 0) {
            counterView.setText(String.format(Locale.ROOT, "%02d",
                    currentIndex + 1) + " / " + totalTracks);
        } else {
            counterView.setText(totalTracks
                    + (totalTracks == 1 ? " TRACK" : " TRACKS"));
        }

        durationMs = Math.max(0,
                (int) Math.round(music.optDouble("duration_s", 0) * 1000));
        baseElapsedMs = Math.max(0,
                (long) Math.round(music.optDouble("elapsed_s", 0) * 1000));
        baseAt = SystemClock.elapsedRealtime();
        updateProgress();

        String upNext = music.isNull("up_next_name") ? ""
                : displayName(music.optString("up_next_name", ""));
        upNextView.setVisibility(upNext.isEmpty() ? View.GONE : View.VISIBLE);
        upNextView.setText(upNext.isEmpty() ? "" : "UP NEXT  \u00b7  " + upNext);

        currentMediaTitle = name;
        currentMediaFolder = folder;
        currentMediaUpNext = upNext;
        updateMediaSessionAndNotification();

        // Queue (older servers omit it entirely; tolerate that).
        JSONArray queueArray = music.optJSONArray("queue");
        if (queueArray != null) {
            queueNames.clear();
            for (int i = 0; i < queueArray.length(); i++) {
                JSONObject item = queueArray.optJSONObject(i);
                if (item == null) continue;
                String qname = displayName(item.optString("name", ""));
                if (!qname.isEmpty()) queueNames.add(qname);
            }
            updateQueueUi(music.has("queue_count")
                    ? music.optInt("queue_count", queueNames.size())
                    : queueNames.size());
        } else if (music.has("queue_count")) {
            updateQueueUi(music.optInt("queue_count", 0));
        }

        if (music.has("instrument") || music.has("presets")) {
            applyInstrumentData(music);
        }

        int musicVolume = music.optInt("volume", musicSeek.getProgress());
        if (!musicSeek.isPressed()) {
            suppressSeek = true;
            musicSeek.setProgress(musicVolume);
            suppressSeek = false;
            musicValue.setText(musicVolume + "%");
        }

        setShuffleUi(music.optBoolean("shuffle", shuffleOn));

        JSONArray playlistArray = music.optJSONArray("playlists");
        if (playlistArray != null) {
            List<Playlist> parsed = new ArrayList<>();
            StringBuilder signature = new StringBuilder();
            for (int i = 0; i < playlistArray.length(); i++) {
                JSONObject item = playlistArray.optJSONObject(i);
                if (item == null) continue;
                String folderName = item.optString("name", "");
                int count = item.optInt("count", 0);
                parsed.add(new Playlist(folderName, count));
                signature.append(folderName).append(':')
                        .append(count).append(';');
            }
            if (!signature.toString().equals(playlistsSignature)) {
                playlistsSignature = signature.toString();
                playlists.clear();
                playlists.addAll(parsed);
                rebuildChips();
            }
        }

        boolean hasPlaylistValue = music.has("playlist")
                && !music.isNull("playlist");
        String nextPlaylist = hasPlaylistValue
                ? music.optString("playlist") : null;
        if (!Objects.equals(nextPlaylist, playlist)) {
            playlist = nextPlaylist;
            rebuildChips();
        }
        rebuildShown();
    }

    private void rebuildTracks(JSONArray tracks) {
        allTracks.clear();
        for (int i = 0; i < tracks.length(); i++) {
            JSONObject item = tracks.optJSONObject(i);
            if (item == null) continue;
            allTracks.add(new Track(item.optInt("id", i + 1),
                    displayName(item.optString("name", "?")),
                    item.optString("folder", "")));
        }
        totalTracks = allTracks.size();
    }

    /** Track names arrive with their file extension; the UI shows titles. */
    private String displayName(String raw) {
        if (raw == null) return "";
        String name = raw.trim();
        int dot = name.lastIndexOf('.');
        if (dot > 0) {
            String ext = name.substring(dot + 1).toLowerCase(Locale.ROOT);
            if (ext.equals("mp3") || ext.equals("flac") || ext.equals("m4a")
                    || ext.equals("wav") || ext.equals("ogg")
                    || ext.equals("opus") || ext.equals("aac")) {
                name = name.substring(0, dot).trim();
            }
        }
        return name;
    }

    private void rebuildShown() {
        if (trackAdapter == null) return;
        shownTracks.clear();
        String query = searchQuery.trim().toLowerCase(Locale.ROOT);
        for (Track track : allTracks) {
            if (!query.isEmpty()) {
                if (!track.name.toLowerCase(Locale.ROOT).contains(query)
                        && !track.folder.toLowerCase(Locale.ROOT).contains(query)) {
                    continue;
                }
            } else if (playlist != null && !playlist.equals(track.folder)) {
                continue;
            }
            shownTracks.add(track);
        }
        trackAdapter.notifyDataSetChanged();
        if (libraryCount != null) {
            int total = allTracks.size();
            libraryCount.setText(shownTracks.size() == total
                    ? total + (total == 1 ? " track" : " tracks")
                    : shownTracks.size() + " of " + total);
        }
    }

    private void scrollLibraryTop() {
        if (trackList == null) return;
        trackList.post(() -> trackList.setSelection(0));
    }

    private void rebuildChips() {
        if (chipRow == null) return;
        chipRow.removeAllViews();
        addChip("All tracks", null, totalTracks, playlist == null);
        for (Playlist folder : playlists) {
            String label = folder.name.isEmpty() ? "Top level" : folder.name;
            addChip(label, folder.name, folder.count,
                    Objects.equals(playlist, folder.name));
        }
    }

    private void addChip(String label, String playlistName, int count,
                         boolean selected) {
        TextView chip = text(label + "  " + count, 11.5f,
                selected ? ACCENT_INK : 0xFFAFB4C2, true);
        chip.setLetterSpacing(0.02f);
        chip.setPadding(dpi(13), dpi(8), dpi(13), dpi(8));
        chip.setBackground(pressable(
                rounded(selected ? ACCENT : SURFACE_HIGH, 18)));
        chip.setOnClickListener(v -> {
            haptic(v);
            if (!Objects.equals(playlist, playlistName)) {
                selectPlaylist(playlistName);
            }
        });
        add(chipRow, chip, ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 8, 0);
    }

    private void selectPlaylist(String playlistName) {
        playlist = playlistName;
        rebuildChips();
        rebuildShown();
        scrollLibraryTop();
        String value = playlistName == null ? "__all__"
                : playlistName.isEmpty() ? "__top__" : playlistName;
        bg.execute(() -> {
            JSONObject snap = sendMusic("playlist", null, value);
            if (snap != null) ui.post(() -> applyMusic(snap));
        });
    }

    // ------------------------------------------------------- presets/queue

    private String presetSignatureOf(List<Preset> list, String cur) {
        StringBuilder sig = new StringBuilder();
        for (Preset p : list) {
            sig.append(p.name).append(':').append(p.program).append(';');
        }
        return sig.append("|cur:").append(cur == null ? "" : cur).toString();
    }

    /**
     * Accepts a state/response object carrying either
     * {@code "instrument":{current,presets}} or a bare {@code "presets"} list.
     * Absent lists leave the current chips untouched; an empty list hides them.
     */
    private void applyInstrumentData(JSONObject obj) {
        try {
            if (obj == null) return;
            JSONObject src = obj.optJSONObject("instrument");
            JSONObject effective = src != null ? src : obj;
            if (effective.has("current") && !effective.isNull("current")) {
                currentPreset = effective.optString("current", currentPreset);
            }
            JSONArray arr = effective.optJSONArray("presets");
            if (arr == null) arr = obj.optJSONArray("presets");
            if (arr != null) {
                List<Preset> parsed = new ArrayList<>();
                for (int i = 0; i < arr.length(); i++) {
                    JSONObject item = arr.optJSONObject(i);
                    if (item == null) continue;
                    String pname = item.optString("name", "");
                    if (pname.isEmpty()) continue;
                    parsed.add(new Preset(pname, item.optInt("program", 0)));
                }
                String sig = presetSignatureOf(parsed, currentPreset);
                if (!sig.equals(presetsSignature)) {
                    presetsSignature = sig;
                    instrumentPresets.clear();
                    instrumentPresets.addAll(parsed);
                    rebuildPresetChips();
                }
            } else if (effective.has("current")) {
                String sig = presetSignatureOf(instrumentPresets, currentPreset);
                if (!sig.equals(presetsSignature)) {
                    presetsSignature = sig;
                    rebuildPresetChips();
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "instrument data parse failed", e);
        }
    }

    private void rebuildPresetChips() {
        if (presetRow == null || presetsSection == null) return;
        presetRow.removeAllViews();
        if (instrumentPresets.isEmpty()) {
            presetsSection.setVisibility(View.GONE);
            return;
        }
        presetsSection.setVisibility(View.VISIBLE);
        for (Preset preset : instrumentPresets) {
            boolean selected = Objects.equals(currentPreset, preset.name);
            TextView chip = text(preset.name, 11.5f,
                    selected ? ACCENT_INK : 0xFFAFB4C2, true);
            chip.setLetterSpacing(0.02f);
            chip.setPadding(dpi(13), dpi(8), dpi(13), dpi(8));
            chip.setBackground(pressable(
                    rounded(selected ? ACCENT : SURFACE_HIGH, 18)));
            final String presetName = preset.name;
            chip.setOnClickListener(v -> {
                haptic(v);
                selectPreset(presetName);
            });
            add(presetRow, chip, ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 8, 0);
        }
    }

    private void selectPreset(String name) {
        if (!connected || name == null) return;
        bg.execute(() -> {
            JSONObject reply = sendRequest(req("cmd", "instrument",
                    "preset", name));
            if (reply != null) {
                ui.post(() -> {
                    if (reply.has("error") && !reply.isNull("error")) {
                        toast(reply.optString("error"));
                    }
                    applyInstrumentData(reply);
                });
            }
        });
    }

    private void updateQueueUi(int count) {
        if (queueLine == null || queueView == null) return;
        int shown = Math.max(count, queueNames.size());
        if (shown <= 0) {
            queueLine.setVisibility(View.GONE);
            queueView.setText("");
            return;
        }
        StringBuilder sb = new StringBuilder();
        sb.append("Queue (").append(shown).append(')');
        if (!queueNames.isEmpty()) {
            sb.append(": ");
            for (int i = 0; i < queueNames.size(); i++) {
                if (i > 0) sb.append(", ");
                sb.append(queueNames.get(i));
            }
        }
        queueView.setText(sb.toString());
        queueLine.setVisibility(View.VISIBLE);
    }

    private void queueAdd(int trackId) {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject snap = sendMusic("queue_add", null, trackId);
            if (snap != null) ui.post(() -> applyMusic(snap));
        });
    }

    private void clearQueue() {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject snap = sendMusic("queue_clear", null, null);
            if (snap != null) ui.post(() -> applyMusic(snap));
        });
    }

    private void selectTrack(Track track) {
        currentId = track.id;
        trackAdapter.notifyDataSetChanged();
        bg.execute(() -> {
            JSONObject snap = sendMusic("select", track.id, null);
            if (snap != null) ui.post(() -> applyMusic(snap));
        });
    }

    // ---------------------------------------------------------------- chrome

    private void updateChrome() {
        if (statusDot == null) return;
        int dot;
        String label;
        if (connected) {
            dot = SUCCESS;
            label = "CONNECTED";
            if (selectedDevice != null) {
                label += " \u00b7 " + deviceName(selectedDevice)
                        .toUpperCase(Locale.ROOT);
            }
        } else if (connecting) {
            dot = ACCENT;
            label = "CONNECTING";
        } else {
            dot = 0xFF5A6070;
            label = bluetoothLabel();
        }
        statusDot.setBackground(circle(dot));
        statusText.setText(label);

        connectPill.setText(connected ? "DISCONNECT"
                : connecting ? "CONNECTING" : "CONNECT");
        connectPill.setEnabled(!connecting);
        GradientDrawable pill = new GradientDrawable();
        pill.setCornerRadius(dpi(22));
        if (!connected) {
            pill.setColor(ACCENT);
            connectPill.setTextColor(ACCENT_INK);
        } else {
            pill.setColor(Color.TRANSPARENT);
            pill.setStroke(dpi(1), STROKE);
            connectPill.setTextColor(TEXT);
        }
        connectPill.setBackground(pressable(pill));
    }

    private String bluetoothLabel() {
        if (adapter == null) return "BLUETOOTH UNAVAILABLE";
        if (!isBluetoothEnabled()) return "BLUETOOTH OFF";
        if (selectedDevice == null) return "PAIR PIANO IN SETTINGS";
        return "READY \u00b7 " + deviceName(selectedDevice)
                .toUpperCase(Locale.ROOT);
    }

    private void showConnected(boolean show) {
        if (controlPanel != null) {
            controlPanel.setVisibility(show ? View.VISIBLE : View.GONE);
        }
        if (connectScroll != null) {
            connectScroll.setVisibility(show ? View.GONE : View.VISIBLE);
        }
        ui.removeCallbacks(ticker);
        if (show) ui.post(ticker);
        if (!show) hideMediaControls();
        updateChrome();
    }

    private void maybeAutoConnect() {
        if (connected || connecting || autoConnectAttempted) return;
        if (!isBluetoothEnabled() || selectedDevice == null) return;
        if (!deviceName(selectedDevice).toLowerCase(Locale.ROOT)
                .contains("piano")) {
            return;
        }
        autoConnectAttempted = true;
        toggleConnection();
    }

    private boolean isBluetoothEnabled() {
        try {
            return adapter != null && adapter.isEnabled();
        } catch (SecurityException e) {
            return false;
        }
    }

    // ------------------------------------------------------------ connection

    private void toggleConnection() {
        if (connecting) return;
        if (connected) {
            bg.execute(this::disconnect);
            return;
        }
        if (adapter == null) {
            toast("Bluetooth is not available on this phone.");
            return;
        }
        if (!hasBtPermission()) {
            requestBtPermissions();
            return;
        }
        if (!isBluetoothEnabled()) {
            try {
                startActivity(new Intent(BluetoothAdapter.ACTION_REQUEST_ENABLE));
            } catch (Exception e) {
                toast("Turn on Bluetooth in Android settings.");
                openBluetoothSettings();
            }
            return;
        }
        if (selectedDevice == null) {
            refreshDevices();
            if (selectedDevice == null) {
                toast("Pair \u201cPiano\u201d in Android Bluetooth settings first.");
                openBluetoothSettings();
                return;
            }
        }

        final BluetoothDevice device = selectedDevice;
        connecting = true;
        updateChrome();
        bg.execute(() -> {
            boolean ok = false;
            try {
                ok = connectSocket(device);
            } catch (Exception e) {
                Log.w(TAG, "connect failed", e);
            }
            final boolean success = ok;
            ui.post(() -> {
                connecting = false;
                if (success) {
                    connected = true;
                    showConnected(true);
                    refreshAll(false);
                } else {
                    closeLink();
                    connected = false;
                    showConnected(false);
                    toast("Connection failed. Is the piano's Bluetooth "
                            + "on (pad key 23)?");
                }
            });
        });
    }

    private boolean connectSocket(BluetoothDevice device) throws Exception {
        adapter.cancelDiscovery();
        BluetoothSocket bluetoothSocket;
        try {
            bluetoothSocket = device.createRfcommSocketToServiceRecord(SPP_UUID);
        } catch (Exception first) {
            Log.w(TAG, "SPP UUID socket failed, trying direct channel", first);
            Method method = device.getClass()
                    .getMethod("createRfcommSocket", int.class);
            bluetoothSocket = (BluetoothSocket) method.invoke(device,
                    RFCOMM_CHANNEL);
        }
        bluetoothSocket.connect();
        synchronized (this) {
            socket = bluetoothSocket;
            in = new BufferedReader(new InputStreamReader(
                    bluetoothSocket.getInputStream(), StandardCharsets.UTF_8));
            out = new BufferedWriter(new OutputStreamWriter(
                    bluetoothSocket.getOutputStream(), StandardCharsets.UTF_8));
        }
        JSONObject ping = sendRequest(req("cmd", "ping"));
        if (ping == null || !ping.optBoolean("ok")) {
            closeLink();
            return false;
        }
        connected = true;
        return true;
    }

    private void disconnect() {
        connected = false;
        closeLink();
        ui.post(() -> {
            showConnected(false);
            toast("Disconnected.");
        });
    }

    private void closeLink() {
        connected = false;
        refreshBusy.set(false);
        synchronized (this) {
            try { if (in != null) in.close(); } catch (Exception ignored) { }
            try { if (out != null) out.close(); } catch (Exception ignored) { }
            try {
                if (socket != null) socket.close();
            } catch (Exception ignored) { }
            in = null;
            out = null;
            socket = null;
        }
    }

    // -------------------------------------------------------------- protocol

    private JSONObject req(String... pairs) {
        JSONObject object = new JSONObject();
        try {
            for (int i = 0; i + 1 < pairs.length; i += 2) {
                object.put(pairs[i], pairs[i + 1]);
            }
        } catch (JSONException ignored) {
            // keys are literals
        }
        return object;
    }

    private synchronized JSONObject sendRequest(JSONObject request) {
        if (out == null || in == null) return null;
        try {
            out.write(request.toString());
            out.write("\n");
            out.flush();
            String line = in.readLine();
            if (line == null) throw new IOException("connection closed");
            return new JSONObject(line);
        } catch (Exception e) {
            Log.w(TAG, "request failed: " + request, e);
            connected = false;
            closeLink();
            ui.post(() -> {
                showConnected(false);
                if (!connecting) toast("Connection lost.");
            });
            return null;
        }
    }

    private JSONObject sendMusic(String action, Integer id, Object value) {
        try {
            JSONObject request = new JSONObject()
                    .put("cmd", "music")
                    .put("action", action);
            if (id != null) request.put("id", id.intValue());
            if (value != null) request.put("value", value);
            return sendRequest(request);
        } catch (JSONException e) {
            return null;
        }
    }

    private void musicAction(String action) {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject snap = sendMusic(action, null, null);
            if (snap != null) ui.post(() -> applyMusic(snap));
        });
    }

    private void refreshAll(boolean light) {
        if (!connected || !refreshBusy.compareAndSet(false, true)) return;
        bg.execute(() -> {
            try {
                JSONObject state = sendRequest(req("cmd", "state"));
                JSONObject musicRequest = req("cmd", "music_state");
                if (light) {
                    try {
                        musicRequest.put("light", true);
                    } catch (JSONException ignored) {
                        // key is a literal
                    }
                }
                JSONObject music = sendRequest(musicRequest);
                if (music != null) {
                    ui.post(() -> {
                        applyState(state);
                        applyMusic(music);
                    });
                }
            } finally {
                refreshBusy.set(false);
            }
        });
    }

    // --------------------------------------------------------------- devices

    private void refreshDevices() {
        devices.clear();
        if (adapter != null && hasBtPermission()) {
            String keep = selectedDevice != null
                    ? selectedDevice.getAddress() : null;
            try {
                List<BluetoothDevice> bonded =
                        new ArrayList<>(adapter.getBondedDevices());
                bonded.sort((a, b) -> deviceName(a)
                        .compareToIgnoreCase(deviceName(b)));
                devices.addAll(bonded);
            } catch (SecurityException e) {
                Log.w(TAG, "bonded device list denied", e);
            }
            BluetoothDevice pick = null;
            if (keep != null) {
                for (BluetoothDevice device : devices) {
                    if (device.getAddress().equals(keep)) {
                        pick = device;
                        break;
                    }
                }
            }
            if (pick == null) {
                for (BluetoothDevice device : devices) {
                    if (deviceName(device).toLowerCase(Locale.ROOT)
                            .contains("piano")) {
                        pick = device;
                        break;
                    }
                }
            }
            if (pick == null && !devices.isEmpty()) pick = devices.get(0);
            selectedDevice = pick;
        } else {
            selectedDevice = null;
        }
        renderDevices();
        updateChrome();
    }

    private String deviceName(BluetoothDevice device) {
        try {
            String name = device.getName();
            return name != null && !name.isEmpty()
                    ? name : device.getAddress();
        } catch (SecurityException e) {
            return device.getAddress();
        }
    }

    private boolean hasBtPermission() {
        return Build.VERSION.SDK_INT < 31
                || checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)
                        == PackageManager.PERMISSION_GRANTED;
    }

    private void requestBtPermissions() {
        List<String> wanted = new ArrayList<>();
        if (Build.VERSION.SDK_INT >= 31) {
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)
                    != PackageManager.PERMISSION_GRANTED) {
                wanted.add(Manifest.permission.BLUETOOTH_CONNECT);
            }
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN)
                    != PackageManager.PERMISSION_GRANTED) {
                wanted.add(Manifest.permission.BLUETOOTH_SCAN);
            }
        }
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                        != PackageManager.PERMISSION_GRANTED) {
            wanted.add(Manifest.permission.POST_NOTIFICATIONS);
        }
        if (!wanted.isEmpty()) {
            requestPermissions(wanted.toArray(new String[0]), 1);
        }
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] permissions,
                                           int[] results) {
        super.onRequestPermissionsResult(code, permissions, results);
        refreshDevices();
    }

    private void openBluetoothSettings() {
        try {
            startActivity(new Intent(
                    android.provider.Settings.ACTION_BLUETOOTH_SETTINGS));
        } catch (Exception e) {
            startActivity(new Intent(android.provider.Settings.ACTION_SETTINGS));
        }
    }

    // --------------------------------------------------------------- dialogs

    private void onPowerClick() {
        if (!connected) return;
        final boolean turnOff = !powerOff;
        confirm(turnOff ? "Power off" : "Power on",
                turnOff
                        ? "The piano goes silent and music pauses. Turning it "
                          + "back on resumes playback."
                        : "The piano service starts again.",
                turnOff ? "POWER OFF" : "POWER ON",
                () -> bg.execute(() -> {
                    JSONObject reply = sendRequest(req("cmd", "power",
                            "action", turnOff ? "off" : "on"));
                    if (reply != null && reply.has("power")) {
                        ui.post(() -> {
                            setPowerUi("off".equals(reply.optString("power")));
                            toast(turnOff ? "Piano off" : "Piano on");
                        });
                    }
                }));
    }

    private void onRestartClick() {
        if (!connected) return;
        confirm("Restart piano",
                "The piano service restarts. Sound stops for a few seconds.",
                "RESTART",
                () -> bg.execute(() -> {
                    JSONObject reply = sendRequest(req("cmd", "service",
                            "action", "restart"));
                    ui.post(() -> toast(reply != null && reply.optBoolean("ok")
                            ? "Piano restarting\u2026" : "Restart failed."));
                }));
    }

    private void confirm(String title, String message, String actionLabel,
                         Runnable action) {
        LinearLayout box = column();
        box.setBackground(rounded(0xFF1A1D26, 20));
        box.setPadding(dpi(22), dpi(20), dpi(22), dpi(14));
        box.addView(text(title, 17, TEXT, true));

        TextView messageView = text(message, 13, MUTED, false);
        messageView.setLineSpacing(dpi(3), 1f);
        add(box, messageView, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);

        LinearLayout buttons = row();
        buttons.setGravity(Gravity.END);
        add(box, buttons, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 18, 0, 0);

        TextView cancel = pillButton("CANCEL", false);
        TextView confirmButton = pillButton(actionLabel, true);
        buttons.addView(cancel);
        add(buttons, confirmButton, ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 10, 0, 0, 0);

        AlertDialog dialog = new AlertDialog.Builder(this)
                .setView(box).create();
        if (dialog.getWindow() != null) {
            dialog.getWindow().setBackgroundDrawable(
                    new ColorDrawable(Color.TRANSPARENT));
        }
        cancel.setOnClickListener(v -> dialog.dismiss());
        confirmButton.setOnClickListener(v -> {
            dialog.dismiss();
            action.run();
        });
        dialog.show();
    }

    private TextView pillButton(String label, boolean filled) {
        TextView button = text(label, 11, filled ? ACCENT_INK : MUTED, true);
        button.setLetterSpacing(0.14f);
        button.setGravity(Gravity.CENTER);
        button.setPadding(dpi(16), dpi(10), dpi(16), dpi(10));
        button.setBackground(pressable(filled
                ? rounded(ACCENT, 22)
                : strokeBox(0x00000000, STROKE, 22)));
        return button;
    }

    // --------------------------------------------------------------- listing

    private static final class Track {
        final int id;
        final String name;
        final String folder;

        Track(int id, String name, String folder) {
            this.id = id;
            this.name = name;
            this.folder = folder;
        }
    }

    private static final class Preset {
        final String name;
        final int program;

        Preset(String name, int program) {
            this.name = name;
            this.program = program;
        }
    }

    private static final class Playlist {
        final String name;
        final int count;

        Playlist(String name, int count) {
            this.name = name;
            this.count = count;
        }
    }

    private final class TrackAdapter extends BaseAdapter {
        private final class Holder {
            TextView number;
            TextView title;
            TextView folder;
            TextView queueButton;
        }

        @Override public int getCount() {
            return shownTracks.size();
        }

        @Override public Object getItem(int position) {
            return shownTracks.get(position);
        }

        @Override public long getItemId(int position) {
            return shownTracks.get(position).id;
        }

        @Override public View getView(int position, View convertView, ViewGroup parent) {
            Holder holder;
            if (convertView == null) {
                LinearLayout item = row();
                item.setPadding(dpi(6), dpi(12), dpi(10), dpi(12));

                holder = new Holder();
                holder.number = text("", 10.5f, MUTED, true);
                holder.number.setGravity(Gravity.CENTER);
                holder.number.setLetterSpacing(0.04f);
                item.addView(holder.number, new LinearLayout.LayoutParams(
                        dpi(34), ViewGroup.LayoutParams.WRAP_CONTENT));

                LinearLayout titles = column();
                titles.setLayoutParams(new LinearLayout.LayoutParams(0,
                        ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
                holder.title = text("", 14, TEXT, true);
                holder.title.setMaxLines(1);
                holder.title.setEllipsize(TextUtils.TruncateAt.END);
                titles.addView(holder.title);
                holder.folder = text("", 10, MUTED, false);
                holder.folder.setMaxLines(1);
                holder.folder.setEllipsize(TextUtils.TruncateAt.END);
                LinearLayout.LayoutParams folderLp = new LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT);
                folderLp.setMargins(0, dpi(3), 0, 0);
                titles.addView(holder.folder, folderLp);
                item.addView(titles);

                holder.queueButton = text("+ Queue", 10.5f, ACCENT, true);
                holder.queueButton.setLetterSpacing(0.04f);
                holder.queueButton.setGravity(Gravity.CENTER);
                holder.queueButton.setPadding(dpi(9), dpi(5), dpi(9), dpi(5));
                holder.queueButton.setBackground(pressable(
                        strokeBox(0x00000000, STROKE, 10)));
                LinearLayout.LayoutParams queueButtonLp =
                        new LinearLayout.LayoutParams(
                                ViewGroup.LayoutParams.WRAP_CONTENT,
                                ViewGroup.LayoutParams.WRAP_CONTENT);
                queueButtonLp.setMargins(dpi(8), 0, 0, 0);
                item.addView(holder.queueButton, queueButtonLp);

                item.setTag(holder);
                convertView = item;
            } else {
                holder = (Holder) convertView.getTag();
            }

            Track track = shownTracks.get(position);
            boolean current = currentId != null && currentId == track.id;
            holder.number.setText(String.format(Locale.ROOT, "%02d", position + 1));
            holder.number.setTextColor(current ? ACCENT : 0xFF5D6272);
            holder.title.setText(track.name);
            holder.title.setTextColor(current ? ACCENT : 0xFFE7E5DE);
            holder.folder.setText(track.folder.isEmpty() ? "Top level" : track.folder);
            if (holder.queueButton != null) {
                // A clickable child consumes the tap, so the row's
                // select-on-click does not fire and playback is unchanged.
                holder.queueButton.setOnClickListener(v -> {
                    haptic(v);
                    queueAdd(track.id);
                });
            }
            return convertView;
        }
    }

    // ---------------------------------------------------------------- icons

    /** Minimal canvas-drawn icon set, tuned for the dark gold surface. */
    private static final class IconView extends View {
        static final int PLAY = 0;
        static final int PAUSE = 1;
        static final int PREV = 2;
        static final int NEXT = 3;
        static final int RESTART = 4;
        static final int SHUFFLE = 5;
        static final int REFRESH = 6;

        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Path path = new Path();
        private int kind = PLAY;
        private int tint = 0xFFFFFFFF;

        IconView(Context context) {
            super(context);
            paint.setStyle(Paint.Style.FILL_AND_STROKE);
            paint.setStrokeJoin(Paint.Join.ROUND);
            paint.setStrokeCap(Paint.Cap.ROUND);
        }

        void set(int kind, int tint) {
            this.kind = kind;
            this.tint = tint;
            invalidate();
        }

        @Override protected void onDraw(Canvas canvas) {
            int w = getWidth();
            int h = getHeight();
            float size = Math.min(w, h);
            float cx = w / 2f;
            float cy = h / 2f;
            paint.setColor(tint);

            switch (kind) {
                case PLAY: {
                    float side = size * 0.52f;
                    path.reset();
                    path.moveTo(cx - side * 0.34f, cy - side);
                    path.lineTo(cx + side * 0.86f, cy);
                    path.lineTo(cx - side * 0.34f, cy + side);
                    path.close();
                    canvas.drawPath(path, paint);
                    break;
                }
                case PAUSE: {
                    float barW = size * 0.17f;
                    float barH = size * 0.62f;
                    float gap = size * 0.14f;
                    RectF left = new RectF(cx - gap - barW, cy - barH / 2,
                            cx - gap, cy + barH / 2);
                    RectF right = new RectF(cx + gap, cy - barH / 2,
                            cx + gap + barW, cy + barH / 2);
                    float radius = barW * 0.28f;
                    canvas.drawRoundRect(left, radius, radius, paint);
                    canvas.drawRoundRect(right, radius, radius, paint);
                    break;
                }
                case PREV:
                case NEXT: {
                    boolean forward = kind == NEXT;
                    float scale = forward ? 1f : -1f;
                    float side = size * 0.26f;
                    path.reset();
                    path.moveTo(cx - scale * side * 0.9f, cy - side);
                    path.lineTo(cx + scale * side * 0.9f, cy);
                    path.lineTo(cx - scale * side * 0.9f, cy + side);
                    path.close();
                    canvas.drawPath(path, paint);

                    paint.setStyle(Paint.Style.FILL);
                    float barW = size * 0.09f;
                    float barH = side * 2f;
                    RectF bar = new RectF(cx + scale * side * 1.05f - barW / 2,
                            cy - barH / 2,
                            cx + scale * side * 1.05f + barW / 2,
                            cy + barH / 2);
                    canvas.drawRoundRect(bar, barW / 2, barW / 2, paint);
                    paint.setStyle(Paint.Style.FILL_AND_STROKE);
                    break;
                }
                case RESTART:
                case REFRESH: {
                    float radius = size * 0.30f;
                    float stroke = size * 0.10f;
                    paint.setStyle(Paint.Style.STROKE);
                    paint.setStrokeWidth(stroke);
                    paint.setStrokeCap(Paint.Cap.ROUND);
                    RectF arc = new RectF(cx - radius, cy - radius,
                            cx + radius, cy + radius);
                    float start = kind == RESTART ? 40f : 55f;
                    canvas.drawArc(arc, start, 285f, false, paint);
                    paint.setStyle(Paint.Style.FILL);
                    double tipX = cx + radius * Math.cos(Math.toRadians(start - 15));
                    double tipY = cy + radius * Math.sin(Math.toRadians(start - 15));
                    float arrow = size * 0.11f;
                    path.reset();
                    path.moveTo((float) tipX + arrow, (float) tipY - arrow);
                    path.lineTo((float) tipX + arrow * 0.15f, (float) tipY + arrow * 0.9f);
                    path.lineTo((float) tipX - arrow, (float) tipY - arrow * 0.1f);
                    path.close();
                    canvas.drawPath(path, paint);
                    paint.setStyle(Paint.Style.FILL_AND_STROKE);
                    break;
                }
                case SHUFFLE: {
                    float s = size * 0.32f;
                    float stroke = size * 0.085f;
                    paint.setStyle(Paint.Style.STROKE);
                    paint.setStrokeWidth(stroke);
                    canvas.drawLine(cx - s, cy + s * 0.62f, cx + s * 0.62f, cy - s * 0.62f, paint);
                    canvas.drawLine(cx - s, cy - s * 0.62f, cx + s * 0.62f, cy + s * 0.62f, paint);
                    paint.setStyle(Paint.Style.FILL);
                    float arrow = size * 0.13f;
                    path.reset();
                    path.moveTo(cx + s * 0.95f, cy - s * 0.62f - arrow * 0.55f);
                    path.lineTo(cx + s * 0.95f, cy - s * 0.62f + arrow * 0.55f);
                    path.lineTo(cx + s * 0.95f - arrow, cy - s * 0.62f);
                    path.close();
                    canvas.drawPath(path, paint);
                    path.reset();
                    path.moveTo(cx + s * 0.95f, cy + s * 0.62f - arrow * 0.55f);
                    path.lineTo(cx + s * 0.95f, cy + s * 0.62f + arrow * 0.55f);
                    path.lineTo(cx + s * 0.95f - arrow, cy + s * 0.62f);
                    path.close();
                    canvas.drawPath(path, paint);
                    paint.setStyle(Paint.Style.FILL_AND_STROKE);
                    break;
                }
                default:
                    break;
            }
        }
    }

    /** Thin gold progress track with a leading knob; tap/drag to seek. */
    private static final class ProgressView extends View {
        interface OnSeek { void onSeek(float fraction); }
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private float fraction = 0f;
        boolean dragging = false;
        private OnSeek onSeek;

        ProgressView(Context context) { super(context); }

        void setOnSeekFraction(OnSeek cb) { this.onSeek = cb; setClickable(true); }

        void setFraction(float value) {
            float clamped = Math.max(0f, Math.min(1f, value));
            if (Math.abs(clamped - fraction) < 0.0005f) return;
            fraction = clamped;
            invalidate();
        }

        private void seekTo(float x) {
            int w = getWidth();
            float inset = Math.max(6f, getHeight() * 0.17f);
            float span = Math.max(1f, w - inset * 2);
            fraction = Math.max(0f, Math.min(1f, (x - inset) / span));
            invalidate();
        }

        @Override public boolean onTouchEvent(android.view.MotionEvent e) {
            if (onSeek == null) return super.onTouchEvent(e);
            switch (e.getActionMasked()) {
                case android.view.MotionEvent.ACTION_DOWN:
                    dragging = true; getParent().requestDisallowInterceptTouchEvent(true);
                    seekTo(e.getX()); return true;
                case android.view.MotionEvent.ACTION_MOVE:
                    seekTo(e.getX()); return true;
                case android.view.MotionEvent.ACTION_UP:
                case android.view.MotionEvent.ACTION_CANCEL:
                    seekTo(e.getX()); dragging = false;
                    if (onSeek != null) onSeek.onSeek(fraction);
                    performClick(); return true;
                default: return super.onTouchEvent(e);
            }
        }

        @Override public boolean performClick() { return super.performClick(); }

        @Override protected void onDraw(Canvas canvas) {
            int w = getWidth();
            float h = getHeight();
            float mid = h / 2f;
            float track = Math.max(3f, h * 0.17f);
            float radius = track / 2f;
            float top = mid - radius;
            paint.setStyle(Paint.Style.FILL);
            paint.setColor(0xFF2B2F3A);
            canvas.drawRoundRect(new RectF(0, top, w, top + track), radius, radius, paint);

            float knob = track * (dragging ? 1.9f : 1.3f);
            float inset = Math.max(6f, track);
            float end = inset + Math.max(0f, w - inset * 2) * fraction;
            paint.setColor(ACCENT);
            canvas.drawRoundRect(new RectF(0, top, Math.max(end, track), top + track),
                    radius, radius, paint);

            canvas.drawCircle(end, mid, knob / 2f, paint);
        }
    }
}
