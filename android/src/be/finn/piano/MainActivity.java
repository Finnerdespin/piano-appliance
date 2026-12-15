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
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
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
import android.database.Cursor;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.text.Editable;
import android.text.InputType;
import android.text.TextUtils;
import android.text.TextWatcher;
import android.util.Log;
import android.provider.MediaStore;
import android.provider.OpenableColumns;
import android.view.Gravity;
import android.view.HapticFeedbackConstants;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.BaseAdapter;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.HorizontalScrollView;
import android.widget.LinearLayout;
import android.widget.ListView;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.Spinner;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.io.OutputStreamWriter;
import java.lang.reflect.Method;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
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
    private static final int REQ_SF = 4102;
    private static final int REQ_MUSIC = 4103;
    private static final String PREFS = "piano";
    private static final String PREF_PANEL_PIN = "panelPin";

    // SeekBar kinds for the shared slider rows.
    private static final int KIND_MASTER = 0;
    private static final int KIND_MUSIC = 1;
    private static final int KIND_GAIN = 2;    // 0..60 steps of 0.05
    private static final int KIND_PIANO = 3;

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
    private TextView statusSummary;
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
    private FrameLayout repeatButton;
    private IconView repeatIcon;
    private TextView repeatLabel;
    private String repeatMode = "off";

    // Mixer and system
    private TextView masterValue;
    private TextView musicValue;
    private SeekBar masterSeek;
    private SeekBar musicSeek;
    private SeekBar gainSeek;
    private TextView gainValue;
    private SeekBar pianoSeek;
    private TextView pianoValue;
    private TextView chimeToggle;
    private boolean chimeOn = true;
    private TextView displaySongPill;
    private TextView displayOffPill;
    private TextView volMasterPill;
    private TextView volPianoPill;
    private TextView volMusicPill;
    private TextView[] crossfadePills;
    private int crossfadeSeconds = 5;
    private String volumeMode = "master";
    private String displayMode = "song";
    private TextView powerButton;
    private boolean suppressSeek = false;
    private int masterVolume = 0;
    private long lastVolumeKeyAt = 0;

    // Latest extras carried by /api/state
    private String localIp = null;
    private boolean wifiHotspotOn = false;
    private String latestLog = "";

    // Soundfonts
    private LinearLayout soundfontsSection;
    private TextView sfCurrentView;
    private LinearLayout sfList;
    private final List<String> sfPaths = new ArrayList<>();
    private final List<String> sfLabels = new ArrayList<>();
    private final List<Long> sfSizes = new ArrayList<>();
    private String sfCurrent = null;
    private String sfSelected = null;

    // Recently played
    private LinearLayout historySection;
    private LinearLayout historyRow;
    private String historySignature = "";

    // Queue dialog
    private final List<IdName> queueItems = new ArrayList<>();
    private AlertDialog queueDialog = null;
    private LinearLayout queueDialogList = null;

    // Library-health dialog/poller
    private AlertDialog libHealthDialog = null;
    private TextView libHealthStatusView = null;
    private TextView libHealthSummaryView = null;
    private boolean libHealthPolling = false;
    private Runnable libHealthPoller = null;

    // Panel-settings screen
    private ScrollView settingsScroll;
    private boolean settingsOpen = false;
    private LinearLayout keymapBox;
    private TextView keymapState;
    private TextView padPinState;
    private TextView panelPinState;
    private EditText padCodeInput;
    private EditText panelPinInput;
    private EditText panelPinEnterInput;
    private final List<Spinner> padKeySpinners = new ArrayList<>();
    private final List<List<String>> padSpinnerActionIds = new ArrayList<>();
    private LinearLayout lightsGrid;
    private TextView lightsState;
    private LinearLayout paletteRow;
    private final TextView[] ledCells = new TextView[24];
    private final List<TextView> paletteSwatches = new ArrayList<>();
    private final List<int[]> paletteRgbs = new ArrayList<>();
    private int[] chosenRgb = new int[]{255, 255, 255};
    private int chosenPaletteIndex = 0;
    private boolean lightsAvailable = false;
    private final Map<Integer, int[]> paintedLeds = new LinkedHashMap<>();

    // Panel PIN kept on-device for HTTP uploads/downloads
    private String panelPinStored = "";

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

        try {
            panelPinStored = getSharedPreferences(PREFS, MODE_PRIVATE)
                    .getString(PREF_PANEL_PIN, "");
            if (panelPinStored == null) panelPinStored = "";
        } catch (Exception ignored) {
            panelPinStored = "";
        }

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
        settingsScroll = buildSettingsPanel();
        content.addView(connectScroll, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        content.addView(controlPanel, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        content.addView(settingsScroll, new FrameLayout.LayoutParams(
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

        statusSummary = text("", 9f, MUTED, false);
        statusSummary.setLetterSpacing(0.04f);
        statusSummary.setMaxLines(2);
        statusSummary.setEllipsize(TextUtils.TruncateAt.END);
        statusSummary.setVisibility(View.GONE);
        LinearLayout.LayoutParams summaryLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        summaryLp.setMargins(0, dpi(3), dpi(10), 0);
        titles.addView(statusSummary, summaryLp);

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
        progressView.setOnPreviewFraction(f -> {
            if (durationMs <= 0) return;
            elapsedText.setText(formatTime((long) (durationMs * f)));
        });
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
        queueLine.setOnClickListener(v -> {
            haptic(v);
            showQueueDialog();
        });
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

        // Second transport row: stop + repeat (keeps the main row compact).
        LinearLayout transport2 = row();
        transport2.setGravity(Gravity.CENTER);
        add(panel, transport2, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        add(transport2, iconButton(IconView.STOP, 44, false,
                v -> musicAction("stop")), dpi(44), dpi(44), 0, 0, 12, 0);

        repeatButton = new FrameLayout(this);
        repeatButton.setBackground(pressable(rounded(SURFACE_HIGH, 22)));
        LinearLayout repeatInner = row();
        repeatInner.setGravity(Gravity.CENTER);
        repeatIcon = new IconView(this);
        repeatIcon.set(IconView.REPEAT, MUTED);
        repeatInner.addView(repeatIcon, new LinearLayout.LayoutParams(
                dpi(20), dpi(20)));
        repeatLabel = text("Repeat off", 11, TEXT, true);
        LinearLayout.LayoutParams repeatLabelLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        repeatLabelLp.setMargins(dpi(8), 0, 0, 0);
        repeatInner.addView(repeatLabel, repeatLabelLp);
        repeatButton.addView(repeatInner, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER));
        repeatButton.setOnClickListener(v -> {
            haptic(v);
            cycleRepeat();
        });
        add(transport2, repeatButton, dpi(138), dpi(44));

        // Test-sound card: chord/panic buttons + one-octave key strip.
        LinearLayout playExtras = column();
        playExtras.setBackground(rounded(SURFACE, 20));
        playExtras.setPadding(dpi(16), dpi(12), dpi(16), dpi(12));
        add(panel, playExtras, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);
        playExtras.addView(eyebrow("TEST SOUND"));

        LinearLayout playButtons = row();
        add(playExtras, playButtons, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);
        TextView chordButton = pillButton("Test chord", false);
        LinearLayout.LayoutParams chordLp = new LinearLayout.LayoutParams(
                0, dpi(42), 1f);
        playButtons.addView(chordButton, chordLp);
        chordButton.setOnClickListener(v -> {
            haptic(v);
            testChord();
        });
        TextView panicButton = pillButton("All notes off", false);
        LinearLayout.LayoutParams panicLp = new LinearLayout.LayoutParams(
                0, dpi(42), 1f);
        panicLp.setMargins(dpi(10), 0, 0, 0);
        playButtons.addView(panicButton, panicLp);
        panicButton.setOnClickListener(v -> {
            haptic(v);
            allNotesOff();
        });

        LinearLayout keyStrip = row();
        add(playExtras, keyStrip, ViewGroup.LayoutParams.MATCH_PARENT,
                dpi(56), 0, 10, 0, 0);
        int[] keyNotes = new int[]{60, 62, 64, 65, 67, 69, 71};
        String[] keyLabels = new String[]{"C4", "D4", "E4", "F4", "G4", "A4", "B4"};
        for (int i = 0; i < keyNotes.length; i++) {
            final int note = keyNotes[i];
            TextView key = text(keyLabels[i], 11, ACCENT_INK, true);
            key.setGravity(Gravity.CENTER);
            key.setBackground(strokeBox(0xFFE9E6DD, 0xFFB9B4A6, 8));
            LinearLayout.LayoutParams keyLp = new LinearLayout.LayoutParams(
                    0, ViewGroup.LayoutParams.MATCH_PARENT, 1f);
            if (i > 0) keyLp.setMargins(dpi(4), 0, 0, 0);
            keyStrip.addView(key, keyLp);
            key.setOnTouchListener((v, e) -> {
                switch (e.getActionMasked()) {
                    case MotionEvent.ACTION_DOWN:
                        try {
                            if (v.getParent() != null) {
                                v.getParent().requestDisallowInterceptTouchEvent(true);
                            }
                        } catch (Exception ignored) { }
                        v.setBackground(rounded(ACCENT, 8));
                        sendMidiAsync("note_on", note, 90);
                        return true;
                    case MotionEvent.ACTION_UP:
                    case MotionEvent.ACTION_CANCEL:
                        v.setBackground(strokeBox(0xFFE9E6DD, 0xFFB9B4A6, 8));
                        sendMidiAsync("note_off", note, 0);
                        return true;
                    default:
                        return false;
                }
            });
        }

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

        soundfontsSection = column();
        soundfontsSection.setBackground(rounded(SURFACE, 20));
        soundfontsSection.setPadding(dpi(16), dpi(12), dpi(16), dpi(12));
        soundfontsSection.setVisibility(View.GONE);
        LinearLayout sfHead = row();
        sfHead.addView(eyebrow("SOUNDFONTS"));
        sfHead.addView(spacer());
        TextView sfRefresh = text("REFRESH", 9.5f, ACCENT, true);
        sfRefresh.setLetterSpacing(0.14f);
        sfRefresh.setPadding(dpi(8), dpi(4), dpi(8), dpi(4));
        sfRefresh.setOnClickListener(v -> {
            haptic(v);
            fetchSoundfonts();
        });
        sfHead.addView(sfRefresh);
        soundfontsSection.addView(sfHead);
        sfCurrentView = text("", 10.5f, MUTED, false);
        sfCurrentView.setMaxLines(1);
        sfCurrentView.setEllipsize(TextUtils.TruncateAt.END);
        add(soundfontsSection, sfCurrentView, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 6, 0, 0);
        sfList = column();
        add(soundfontsSection, sfList, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        LinearLayout sfButtons = row();
        add(soundfontsSection, sfButtons, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);
        TextView sfUse = pillButton("Use selected", true);
        LinearLayout.LayoutParams sfUseLp = new LinearLayout.LayoutParams(
                0, dpi(42), 1f);
        sfButtons.addView(sfUse, sfUseLp);
        sfUse.setOnClickListener(v -> {
            haptic(v);
            useSelectedSoundfont();
        });
        TextView sfUpload = pillButton("Upload…", false);
        LinearLayout.LayoutParams sfUploadLp = new LinearLayout.LayoutParams(
                0, dpi(42), 1f);
        sfUploadLp.setMargins(dpi(10), 0, 0, 0);
        sfButtons.addView(sfUpload, sfUploadLp);
        sfUpload.setOnClickListener(v -> {
            haptic(v);
            pickFile(REQ_SF, "*/*");
        });
        add(panel, soundfontsSection, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);

        LinearLayout volume = column();
        volume.setBackground(rounded(SURFACE, 20));
        volume.setPadding(dpi(16), dpi(6), dpi(16), dpi(8));
        add(panel, volume, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);

        volume.addView(volumeRow("MASTER", KIND_MASTER));
        View separator = new View(this);
        separator.setBackgroundColor(0xFF232733);
        add(volume, separator, ViewGroup.LayoutParams.MATCH_PARENT,
                dpi(1), 0, 2, 0, 2);
        volume.addView(volumeRow("MUSIC", KIND_MUSIC));
        add(volume, volumeSeparator(), ViewGroup.LayoutParams.MATCH_PARENT,
                dpi(1), 0, 2, 0, 2);
        volume.addView(volumeRow("GAIN", KIND_GAIN));
        add(volume, volumeSeparator(), ViewGroup.LayoutParams.MATCH_PARENT,
                dpi(1), 0, 2, 0, 2);
        volume.addView(volumeRow("PIANO", KIND_PIANO));
        add(volume, volumeSeparator(), ViewGroup.LayoutParams.MATCH_PARENT,
                dpi(1), 0, 2, 0, 2);

        // Ready-chime toggle row.
        LinearLayout chimeRow = row();
        TextView chimeLabel = text("READY CHIME", 9.5f, MUTED, true);
        chimeLabel.setLetterSpacing(0.16f);
        chimeRow.addView(chimeLabel, new LinearLayout.LayoutParams(dpi(92),
                ViewGroup.LayoutParams.WRAP_CONTENT));
        chimeToggle = text("ON", 10.5f, ACCENT, true);
        chimeToggle.setLetterSpacing(0.12f);
        chimeToggle.setGravity(Gravity.CENTER);
        chimeToggle.setPadding(dpi(14), dpi(7), dpi(14), dpi(7));
        chimeToggle.setOnClickListener(v -> {
            haptic(v);
            boolean next = !chimeOn;
            setChimeUi(next);
            bg.execute(() -> {
                try {
                    JSONObject reply = sendRequest(new JSONObject()
                            .put("cmd", "config").put("chime", next));
                    if (reply != null && reply.has("error")) {
                        ui.post(() -> toast(reply.optString("error")));
                    }
                } catch (JSONException ignored) {
                    // literal keys/values
                }
            });
        });
        chimeRow.addView(chimeToggle);
        add(volume, chimeRow, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 2, 0, 2);
        add(volume, volumeSeparator(), ViewGroup.LayoutParams.MATCH_PARENT,
                dpi(1), 0, 2, 0, 2);

        // Display + pad volume-keys steering segmented rows.
        LinearLayout displayRow = row();
        TextView displayLabel = text("DISPLAY", 9.5f, MUTED, true);
        displayLabel.setLetterSpacing(0.16f);
        displayRow.addView(displayLabel, new LinearLayout.LayoutParams(dpi(64),
                ViewGroup.LayoutParams.WRAP_CONTENT));
        displaySongPill = segmentPill("Song");
        displayOffPill = segmentPill("Off");
        LinearLayout.LayoutParams displayOffLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        displayOffLp.setMargins(dpi(8), 0, 0, 0);
        displayRow.addView(displaySongPill);
        displayRow.addView(displayOffPill, displayOffLp);
        displaySongPill.setOnClickListener(v -> {
            haptic(v);
            setDisplayMode("song");
        });
        displayOffPill.setOnClickListener(v -> {
            haptic(v);
            setDisplayMode("off");
        });
        add(volume, displayRow, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 4, 0, 2);
        styleSegment(displaySongPill, true);
        styleSegment(displayOffPill, false);

        LinearLayout volModeRow = row();
        TextView volModeLabel = text("VOL KEYS", 9.5f, MUTED, true);
        volModeLabel.setLetterSpacing(0.16f);
        volModeRow.addView(volModeLabel, new LinearLayout.LayoutParams(dpi(64),
                ViewGroup.LayoutParams.WRAP_CONTENT));
        volMasterPill = segmentPill("Master");
        volPianoPill = segmentPill("Piano");
        volMusicPill = segmentPill("Music");
        LinearLayout.LayoutParams volPianoLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        volPianoLp.setMargins(dpi(8), 0, 0, 0);
        LinearLayout.LayoutParams volMusicLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        volMusicLp.setMargins(dpi(8), 0, 0, 0);
        volModeRow.addView(volMasterPill);
        volModeRow.addView(volPianoPill, volPianoLp);
        volModeRow.addView(volMusicPill, volMusicLp);
        volMasterPill.setOnClickListener(v -> {
            haptic(v);
            setVolumeMode("master");
        });
        volPianoPill.setOnClickListener(v -> {
            haptic(v);
            setVolumeMode("piano");
        });
        volMusicPill.setOnClickListener(v -> {
            haptic(v);
            setVolumeMode("music");
        });
        add(volume, volModeRow, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 2, 0, 2);
        setVolumeModeUi(volumeMode);
        setChimeUi(chimeOn);

        LinearLayout crossfadeRow = row();
        TextView crossfadeLabel = text("CROSSFADE", 9.5f, MUTED, true);
        crossfadeLabel.setLetterSpacing(0.16f);
        crossfadeRow.addView(crossfadeLabel, new LinearLayout.LayoutParams(dpi(64),
                ViewGroup.LayoutParams.WRAP_CONTENT));
        final int[] crossfadeValues = {0, 2, 5, 10, 15};
        final String[] crossfadeNames = {"Off", "2s", "5s", "10s", "15s"};
        crossfadePills = new TextView[crossfadeValues.length];
        for (int i = 0; i < crossfadeValues.length; i++) {
            final int secs = crossfadeValues[i];
            TextView pill = segmentPill(crossfadeNames[i]);
            crossfadePills[i] = pill;
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT);
            if (i > 0) lp.setMargins(dpi(8), 0, 0, 0);
            crossfadeRow.addView(pill, lp);
            pill.setOnClickListener(v -> {
                haptic(v);
                setCrossfade(secs);
            });
        }
        add(volume, crossfadeRow, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 2, 0, 2);
        setCrossfadeUi(crossfadeSeconds);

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

        LinearLayout serviceRow = row();
        TextView serviceStart = text("START SERVICE", 10.5f, MUTED, true);
        serviceStart.setLetterSpacing(0.14f);
        serviceStart.setGravity(Gravity.CENTER);
        serviceStart.setBackground(pressable(strokeBox(0x00000000, STROKE, 14)));
        serviceStart.setOnClickListener(v -> {
            haptic(v);
            serviceAction("start");
        });
        LinearLayout.LayoutParams serviceStartLp = new LinearLayout.LayoutParams(
                0, dpi(42), 1f);
        serviceStartLp.setMargins(0, 0, dpi(8), 0);
        serviceRow.addView(serviceStart, serviceStartLp);
        TextView serviceStop = text("STOP SERVICE", 10.5f, MUTED, true);
        serviceStop.setLetterSpacing(0.14f);
        serviceStop.setGravity(Gravity.CENTER);
        serviceStop.setBackground(pressable(strokeBox(0x00000000, STROKE, 14)));
        serviceStop.setOnClickListener(v -> {
            haptic(v);
            serviceAction("stop");
        });
        serviceRow.addView(serviceStop, new LinearLayout.LayoutParams(
                0, dpi(42), 1f));
        add(panel, serviceRow, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);

        LinearLayout systemCard = column();
        systemCard.setBackground(rounded(SURFACE, 20));
        systemCard.setPadding(dpi(16), dpi(12), dpi(16), dpi(12));
        add(panel, systemCard, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);
        systemCard.addView(eyebrow("SYSTEM"));

        LinearLayout sysRow1 = row();
        add(systemCard, sysRow1, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);
        TextView hotspotBtn = pillButton("Hotspot toggle", false);
        hotspotBtn.setOnClickListener(v -> {
            haptic(v);
            toggleHotspot();
        });
        LinearLayout.LayoutParams hotspotLp = new LinearLayout.LayoutParams(
                0, dpi(42), 1f);
        hotspotLp.setMargins(0, 0, dpi(8), 0);
        sysRow1.addView(hotspotBtn, hotspotLp);
        TextView updateBtn = pillButton("Check for updates", false);
        updateBtn.setOnClickListener(v -> {
            haptic(v);
            checkForUpdates();
        });
        sysRow1.addView(updateBtn, new LinearLayout.LayoutParams(0, dpi(42), 1f));

        LinearLayout sysRow2 = row();
        add(systemCard, sysRow2, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        TextView backupBtn = pillButton("Download backup", false);
        backupBtn.setOnClickListener(v -> {
            haptic(v);
            downloadBackup();
        });
        sysRow2.addView(backupBtn, new LinearLayout.LayoutParams(0, dpi(42), 1f));
        TextView healthBtn = pillButton("Health", false);
        healthBtn.setOnClickListener(v -> {
            haptic(v);
            showHealthDialog();
        });
        LinearLayout.LayoutParams healthLp = new LinearLayout.LayoutParams(
                0, dpi(42), 1f);
        healthLp.setMargins(dpi(8), 0, 0, 0);
        sysRow2.addView(healthBtn, healthLp);

        LinearLayout sysRow3 = row();
        add(systemCard, sysRow3, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        TextView logBtn = pillButton("Log", false);
        logBtn.setOnClickListener(v -> {
            haptic(v);
            showLogDialog();
        });
        sysRow3.addView(logBtn, new LinearLayout.LayoutParams(0, dpi(42), 1f));
        TextView panelSettingsBtn = pillButton("Panel settings", true);
        panelSettingsBtn.setOnClickListener(v -> {
            haptic(v);
            showSettings(true);
        });
        LinearLayout.LayoutParams panelSettingsLp = new LinearLayout.LayoutParams(
                0, dpi(42), 1f);
        panelSettingsLp.setMargins(dpi(8), 0, 0, 0);
        sysRow3.addView(panelSettingsBtn, panelSettingsLp);

        LinearLayout libraryHead = row();
        libraryHead.addView(eyebrow("LIBRARY"));
        libraryHead.addView(spacer());
        libraryCount = text("0 tracks", 10.5f, MUTED, false);
        libraryHead.addView(libraryCount);
        add(libraryHead, iconButton(IconView.REFRESH, 32, false,
                v -> scanAndRefresh()), dpi(32), dpi(32), 8, 0, 0, 0);
        add(panel, libraryHead, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);

        LinearLayout libraryActions = row();
        add(panel, libraryActions, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        TextView uploadMusicBtn = pillButton("Upload music", false);
        uploadMusicBtn.setOnClickListener(v -> {
            haptic(v);
            pickFile(REQ_MUSIC, "audio/*");
        });
        libraryActions.addView(uploadMusicBtn, new LinearLayout.LayoutParams(
                0, dpi(40), 1f));
        TextView checkLibraryBtn = pillButton("Check library", false);
        checkLibraryBtn.setOnClickListener(v -> {
            haptic(v);
            startLibraryHealthCheck();
        });
        LinearLayout.LayoutParams checkLibraryLp = new LinearLayout.LayoutParams(
                0, dpi(40), 1f);
        checkLibraryLp.setMargins(dpi(8), 0, 0, 0);
        libraryActions.addView(checkLibraryBtn, checkLibraryLp);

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

        historySection = column();
        historySection.setVisibility(View.GONE);
        add(historySection, eyebrow("RECENTLY PLAYED"),
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 2, 0, 0);
        HorizontalScrollView historyScroll = new HorizontalScrollView(this);
        historyScroll.setHorizontalScrollBarEnabled(false);
        historyScroll.setClipToPadding(false);
        historyRow = row();
        historyScroll.addView(historyRow, new HorizontalScrollView.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        add(historySection, historyScroll, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 6, 0, 0);
        add(panel, historySection, ViewGroup.LayoutParams.MATCH_PARENT,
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
        trackList.setOnItemLongClickListener((parent, view, position, id) -> {
            if (position >= 0 && position < shownTracks.size()) {
                haptic(view);
                showTrackActions(shownTracks.get(position));
                return true;
            }
            return false;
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

    private View volumeSeparator() {
        View separator = new View(this);
        separator.setBackgroundColor(0xFF232733);
        return separator;
    }

    private LinearLayout volumeRow(String label, int kind) {
        LinearLayout row = row();
        TextView name = text(label, 9.5f, MUTED, true);
        name.setLetterSpacing(0.16f);
        row.addView(name, new LinearLayout.LayoutParams(dpi(64),
                ViewGroup.LayoutParams.WRAP_CONTENT));

        SeekBar seek = new SeekBar(this);
        seek.setMax(kind == KIND_GAIN ? 60 : 100);
        seek.setSplitTrack(false);
        seek.setPadding(dpi(4), 0, dpi(4), 0);
        seek.setProgressTintList(ColorStateList.valueOf(ACCENT));
        seek.setThumbTintList(ColorStateList.valueOf(ACCENT));
        seek.setProgressBackgroundTintList(ColorStateList.valueOf(0xFF2B2F3A));
        seek.setOnSeekBarChangeListener(seekListener(kind));
        LinearLayout.LayoutParams seekLp = new LinearLayout.LayoutParams(
                0, dpi(38), 1f);
        seekLp.setMargins(dpi(8), 0, dpi(8), 0);
        row.addView(seek, seekLp);

        TextView value = text(kind == KIND_GAIN ? "0.00" : "0%", 11.5f, ACCENT, true);
        value.setGravity(Gravity.END);
        row.addView(value, new LinearLayout.LayoutParams(dpi(40),
                ViewGroup.LayoutParams.WRAP_CONTENT));

        switch (kind) {
            case KIND_MASTER:
                masterSeek = seek;
                masterValue = value;
                break;
            case KIND_GAIN:
                gainSeek = seek;
                gainValue = value;
                break;
            case KIND_PIANO:
                pianoSeek = seek;
                pianoValue = value;
                break;
            default:
                musicSeek = seek;
                musicValue = value;
                break;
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

    private String formatGain(int steps) {
        return String.format(Locale.ROOT, "%.2f", steps / 20.0);
    }

    private TextView seekValueView(int kind) {
        switch (kind) {
            case KIND_MASTER: return masterValue;
            case KIND_GAIN: return gainValue;
            case KIND_PIANO: return pianoValue;
            default: return musicValue;
        }
    }

    private SeekBar.OnSeekBarChangeListener seekListener(final int kind) {
        return new SeekBar.OnSeekBarChangeListener() {
            @Override public void onProgressChanged(SeekBar sb, int value,
                                                    boolean fromUser) {
                if (!fromUser) return;
                TextView valueView = seekValueView(kind);
                if (valueView == null) return;
                valueView.setText(kind == KIND_GAIN
                        ? formatGain(value) : value + "%");
            }
            @Override public void onStartTrackingTouch(SeekBar sb) { }
            @Override public void onStopTrackingTouch(SeekBar sb) {
                if (suppressSeek) return;
                final int value = sb.getProgress();
                if (kind == KIND_MASTER) masterVolume = value;
                TextView valueView = seekValueView(kind);
                if (valueView != null) {
                    valueView.setText(kind == KIND_GAIN
                            ? formatGain(value) : value + "%");
                }
                bg.execute(() -> {
                    try {
                        if (kind == KIND_MASTER) {
                            sendRequest(new JSONObject()
                                    .put("cmd", "config")
                                    .put("sink_volume", value));
                        } else if (kind == KIND_GAIN) {
                            // gain restarts FluidSynth server-side (slow reply)
                            JSONObject reply = sendRequest(new JSONObject()
                                    .put("cmd", "config")
                                    .put("gain", value / 20.0));
                            if (reply != null && reply.has("config")) {
                                ui.post(() -> applyState(reply));
                            }
                            if (reply != null && reply.optBoolean("ok")
                                    && reply.optBoolean("restarted")) {
                                ui.post(() -> toast("Gain applied — piano restarting"));
                            }
                        } else if (kind == KIND_PIANO) {
                            JSONObject reply = sendRequest(new JSONObject()
                                    .put("cmd", "config")
                                    .put("piano_volume", value));
                            if (reply != null && reply.has("config")) {
                                ui.post(() -> applyState(reply));
                            }
                        } else {
                            JSONObject snap = sendMusic("volume", null, value);
                            if (snap != null) ui.post(() -> applyMusic(snap));
                        }
                    } catch (JSONException ignored) {
                        // literal keys/values above are always valid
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
                int delta = keyCode == KeyEvent.KEYCODE_VOLUME_UP ? 5 : -5;
                // The phone keys steer whatever the pad volume keys steer
                // (config volume_mode): master, piano or music.
                final SeekBar seek;
                final TextView valueView;
                if ("piano".equals(volumeMode)) {
                    seek = pianoSeek;
                    valueView = pianoValue;
                } else if ("music".equals(volumeMode)) {
                    seek = musicSeek;
                    valueView = musicValue;
                } else {
                    seek = masterSeek;
                    valueView = masterValue;
                }
                int base = seek != null && !seek.isPressed()
                        ? seek.getProgress() : masterVolume;
                final int next = Math.max(0, Math.min(100, base + delta));
                if ("master".equals(volumeMode)) masterVolume = next;
                if (seek != null) {
                    suppressSeek = true;
                    seek.setProgress(next);
                    suppressSeek = false;
                }
                if (valueView != null) valueView.setText(next + "%");
                final String mode = volumeMode;
                try {
                    bg.execute(() -> {
                        try {
                            if ("piano".equals(mode)) {
                                sendRequest(new JSONObject()
                                        .put("cmd", "config")
                                        .put("piano_volume", next));
                            } else if ("music".equals(mode)) {
                                JSONObject snap = sendMusic("volume", null, next);
                                if (snap != null) {
                                    ui.post(() -> applyMusic(snap));
                                }
                            } else {
                                sendRequest(new JSONObject()
                                        .put("cmd", "config")
                                        .put("sink_volume", next));
                            }
                        } catch (JSONException ignored) {
                            // literal keys/values are always valid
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
        applyStatusSummary(state);

        // local_ip is string-or-null; keep the last good value.
        try {
            if (state.has("local_ip") && !state.isNull("local_ip")) {
                String ip = state.optString("local_ip", "");
                if (ip != null && !ip.isEmpty()) localIp = ip;
            }
        } catch (Exception ignored) { }
        if (state.has("wifi_hotspot") && !state.isNull("wifi_hotspot")) {
            wifiHotspotOn = state.optBoolean("wifi_hotspot", wifiHotspotOn);
        }

        // Latest service log lines (array of strings; tolerate a string too).
        try {
            Object logObj = state.opt("log");
            if (logObj instanceof JSONArray) {
                JSONArray lines = (JSONArray) logObj;
                StringBuilder sb = new StringBuilder();
                for (int i = 0; i < lines.length(); i++) {
                    if (i > 0) sb.append('\n');
                    sb.append(lines.optString(i, ""));
                }
                latestLog = sb.toString();
            } else if (logObj instanceof String) {
                latestLog = (String) logObj;
            }
        } catch (Exception ignored) { }

        JSONObject config = state.optJSONObject("config");
        if (config == null) return;
        if (masterSeek != null) {
            int fallback = masterSeek.getProgress();
            int sink = config.has("sink_volume") && !config.isNull("sink_volume")
                    ? config.optInt("sink_volume", fallback)
                    : config.optInt("volume", fallback);
            masterVolume = Math.max(0, Math.min(100, sink));
            if (!masterSeek.isPressed()) {
                suppressSeek = true;
                masterSeek.setProgress(sink);
                suppressSeek = false;
                if (masterValue != null) masterValue.setText(sink + "%");
            }
        }

        if (gainSeek != null && config.has("gain") && !config.isNull("gain")) {
            int steps = Math.round((float) (config.optDouble("gain", 0.7) * 20.0));
            steps = Math.max(0, Math.min(60, steps));
            if (!gainSeek.isPressed()) {
                suppressSeek = true;
                gainSeek.setProgress(steps);
                suppressSeek = false;
                if (gainValue != null) gainValue.setText(formatGain(steps));
            }
        }
        if (pianoSeek != null && config.has("piano_volume")
                && !config.isNull("piano_volume")) {
            int pianoVol = Math.max(0, Math.min(100,
                    config.optInt("piano_volume", pianoSeek.getProgress())));
            if (!pianoSeek.isPressed()) {
                suppressSeek = true;
                pianoSeek.setProgress(pianoVol);
                suppressSeek = false;
                if (pianoValue != null) pianoValue.setText(pianoVol + "%");
            }
        }
        if (config.has("chime") && !config.isNull("chime")) {
            setChimeUi(config.optBoolean("chime", chimeOn));
        }
        if (config.has("display") && !config.isNull("display")) {
            setDisplayUi(config.optString("display", "song"));
        }
        if (config.has("volume_mode") && !config.isNull("volume_mode")) {
            setVolumeModeUi(config.optString("volume_mode", "master"));
            setCrossfadeUi(config.optInt("crossfade_seconds", 5));
        }
        setPowerUi("off".equals(config.optString("power", "on")));
    }

    /** Compact one/two-line appliance status for the header subtitle. */
    private void applyStatusSummary(JSONObject state) {
        if (statusSummary == null) return;
        try {
            List<String> parts = new ArrayList<>();
            if (state.has("service") && !state.isNull("service")) {
                String service = state.optString("service", "");
                if (!service.isEmpty()) parts.add("service " + service);
            }
            if (state.has("keyboard") && !state.isNull("keyboard")) {
                parts.add(state.optBoolean("keyboard", false) ? "A49" : "no A49");
            }
            if (state.has("synth") && !state.isNull("synth")) {
                parts.add(state.optBoolean("synth", false) ? "FluidSynth" : "no synth");
            }
            if (state.has("sink") && !state.isNull("sink")) {
                String sink = state.optString("sink", "");
                if (!sink.isEmpty()) parts.add(sink);
            }
            if (state.has("mute") && !state.isNull("mute")
                    && state.optBoolean("mute", false)) {
                parts.add("muted");
            }
            if (state.has("soundfont_name") && !state.isNull("soundfont_name")) {
                String sfName = state.optString("soundfont_name", "");
                if (!sfName.isEmpty()) parts.add(sfName);
            }
            if (parts.isEmpty()) {
                // Payload carried no status fields (e.g. a bare config
                // reply): keep whatever summary we already show.
                if (statusSummary.getText() == null
                        || statusSummary.getText().length() == 0) {
                    statusSummary.setVisibility(View.GONE);
                }
                return;
            }
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < parts.size(); i++) {
                if (i > 0) sb.append(" \u00b7 ");
                sb.append(parts.get(i));
            }
            statusSummary.setText(sb.toString());
            statusSummary.setVisibility(View.VISIBLE);
        } catch (Exception e) {
            Log.w(TAG, "status summary failed", e);
        }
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

        if (music.has("repeat") && !music.isNull("repeat")) {
            setRepeatUi(music.optString("repeat", "off"));
        }

        // Queue (older servers omit it entirely; tolerate that).
        JSONArray queueArray = music.optJSONArray("queue");
        if (queueArray != null) {
            queueItems.clear();
            queueNames.clear();
            for (int i = 0; i < queueArray.length(); i++) {
                JSONObject item = queueArray.optJSONObject(i);
                if (item == null) continue;
                int qid = item.optInt("id", -1);
                String qname = displayName(item.optString("name", ""));
                if (qname.isEmpty() && qid < 0) continue;
                queueItems.add(new IdName(qid, qname));
                if (!qname.isEmpty()) queueNames.add(qname);
            }
            updateQueueUi(music.has("queue_count")
                    ? music.optInt("queue_count", queueNames.size())
                    : queueNames.size());
            if (queueDialog != null && queueDialog.isShowing()) {
                rebuildQueueDialogList();
            }
        } else if (music.has("queue_count")) {
            updateQueueUi(music.optInt("queue_count", 0));
        }

        JSONArray historyArray = music.optJSONArray("history");
        if (historyArray != null) {
            List<IdName> history = new ArrayList<>();
            StringBuilder sig = new StringBuilder();
            for (int i = 0; i < historyArray.length(); i++) {
                JSONObject item = historyArray.optJSONObject(i);
                if (item == null) continue;
                int hid = item.optInt("id", -1);
                String hname = displayName(item.optString("name", ""));
                if (hname.isEmpty() && hid < 0) continue;
                history.add(new IdName(hid, hname));
                sig.append(hid).append(':');
            }
            if (!sig.toString().equals(historySignature)) {
                historySignature = sig.toString();
                rebuildHistoryChips(history);
            }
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
                    item.optString("folder", ""),
                    item.optString("source", ""),
                    item.optString("path", "")));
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
            // Playlist filter AND query filter (matches the web panel:
            // the query matches name, source or folder).
            if (playlist != null && !playlist.equals(track.folder)) {
                continue;
            }
            if (!query.isEmpty()) {
                if (!track.name.toLowerCase(Locale.ROOT).contains(query)
                        && !track.folder.toLowerCase(Locale.ROOT).contains(query)
                        && !track.source.toLowerCase(Locale.ROOT).contains(query)) {
                    continue;
                }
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
            if (snap != null) ui.post(() -> {
                applyMusic(snap);
                rebuildQueueDialogList();
            });
        });
    }

    private void queueInsertNext(int trackId) {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject snap = sendMusic("queue_insert", null, trackId);
            if (snap != null) ui.post(() -> applyMusic(snap));
            else toast("Could not update the queue.");
        });
    }

    private void queueMove(int from, int to) {
        if (!connected) return;
        bg.execute(() -> {
            try {
                JSONObject move = new JSONObject().put("from", from).put("to", to);
                JSONObject snap = sendMusic("queue_move", null, move);
                if (snap != null) ui.post(() -> {
                    applyMusic(snap);
                    rebuildQueueDialogList();
                });
            } catch (JSONException ignored) {
                // literal keys
            }
        });
    }

    private void queueRemoveAt(int pos) {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject snap = sendMusic("queue_remove", null, pos);
            if (snap != null) ui.post(() -> {
                applyMusic(snap);
                rebuildQueueDialogList();
            });
        });
    }

    private void deleteTrack(Track track) {
        if (!connected || track == null) return;
        bg.execute(() -> {
            JSONObject snap = sendMusic("delete", track.id, null);
            if (snap != null) ui.post(() -> applyMusic(snap));
        });
    }

    /** Library refresh button: rescan on the Pi, then fetch fresh state. */
    private void scanAndRefresh() {
        if (!connected) return;
        toast("Rescanning library…");
        bg.execute(() -> {
            JSONObject snap = sendMusic("scan", null, null);
            if (snap != null) ui.post(() -> applyMusic(snap));
            ui.post(() -> refreshAll(false));
        });
    }

    // ------------------------------------------------------------- repeat UI

    private void setRepeatUi(String mode) {
        if (mode == null || mode.isEmpty()) mode = "off";
        repeatMode = mode;
        if (repeatIcon != null) {
            boolean off = "off".equals(mode);
            repeatIcon.set("one".equals(mode) ? IconView.REPEAT_ONE
                    : IconView.REPEAT, off ? MUTED : ACCENT);
        }
        if (repeatLabel != null) {
            repeatLabel.setText("Repeat " + mode);
            repeatLabel.setTextColor("off".equals(mode) ? TEXT : ACCENT);
        }
        if (repeatButton != null) {
            boolean off = "off".equals(mode);
            repeatButton.setBackground(pressable(off
                    ? rounded(SURFACE_HIGH, 22)
                    : strokeBox(0x2EE8B04B, ACCENT, 22)));
        }
    }

    private void cycleRepeat() {
        if (!connected) return;
        String next = "off".equals(repeatMode) ? "all"
                : "all".equals(repeatMode) ? "one" : "off";
        bg.execute(() -> {
            JSONObject snap = sendMusic("repeat", null, next);
            if (snap != null) ui.post(() -> applyMusic(snap));
        });
    }

    // --------------------------------------------------------- segment rows

    private TextView segmentPill(String label) {
        TextView pill = text(label, 11, 0xFFAFB4C2, true);
        pill.setLetterSpacing(0.02f);
        pill.setGravity(Gravity.CENTER);
        pill.setPadding(dpi(13), dpi(7), dpi(13), dpi(7));
        pill.setBackground(pressable(rounded(SURFACE_HIGH, 18)));
        return pill;
    }

    private void styleSegment(TextView pill, boolean selected) {
        if (pill == null) return;
        pill.setTextColor(selected ? ACCENT_INK : 0xFFAFB4C2);
        pill.setBackground(pressable(
                rounded(selected ? ACCENT : SURFACE_HIGH, 18)));
    }

    private void setDisplayUi(String mode) {
        displayMode = mode == null || mode.isEmpty() ? "song" : mode;
        styleSegment(displaySongPill, !"off".equals(displayMode));
        styleSegment(displayOffPill, "off".equals(displayMode));
    }

    private void setDisplayMode(String mode) {
        if (!connected) return;
        setDisplayUi(mode);
        bg.execute(() -> {
            JSONObject reply = sendRequest(req("cmd", "config", "display", mode));
            if (reply != null && reply.has("error")) {
                ui.post(() -> toast(reply.optString("error")));
            }
        });
    }

    private void setVolumeModeUi(String mode) {
        if (mode == null || mode.isEmpty()) mode = "master";
        volumeMode = mode;
        styleSegment(volMasterPill, "master".equals(mode));
        styleSegment(volPianoPill, "piano".equals(mode));
        styleSegment(volMusicPill, "music".equals(mode));
    }

    private void setVolumeMode(String mode) {
        if (!connected) return;
        setVolumeModeUi(mode);
        bg.execute(() -> {
            JSONObject reply = null;
            try {
                reply = sendRequest(new JSONObject()
                        .put("cmd", "volume_mode").put("volume_mode", mode));
            } catch (JSONException ignored) {
                // literal keys
            }
            if (reply != null) {
                final JSONObject r = reply;
                ui.post(() -> {
                    if (r.has("error")) {
                        toast(r.optString("error"));
                        return;
                    }
                    // SET replies carry config.volume_mode (top-level fallback).
                    String applied = mode;
                    JSONObject cfg = r.optJSONObject("config");
                    if (cfg != null && cfg.has("volume_mode")) {
                        applied = cfg.optString("volume_mode", mode);
                    } else if (r.has("volume_mode")) {
                        applied = r.optString("volume_mode", mode);
                    }
                    setVolumeModeUi(applied);
                });
            }
        });
    }

    private void setCrossfadeUi(int secs) {
        crossfadeSeconds = secs;
        if (crossfadePills == null) return;
        final int[] values = {0, 2, 5, 10, 15};
        for (int i = 0; i < crossfadePills.length && i < values.length; i++) {
            styleSegment(crossfadePills[i], values[i] == secs);
        }
    }

    private void setCrossfade(int secs) {
        if (!connected) return;
        setCrossfadeUi(secs);
        bg.execute(() -> {
            JSONObject reply = sendRequest(req("cmd", "config",
                    "crossfade_seconds", String.valueOf(secs)));
            if (reply != null && reply.has("error")) {
                ui.post(() -> toast(reply.optString("error")));
            }
        });
    }

    private void setChimeUi(boolean on) {
        chimeOn = on;
        if (chimeToggle == null) return;
        chimeToggle.setText(on ? "ON" : "OFF");
        chimeToggle.setTextColor(on ? ACCENT : MUTED);
        chimeToggle.setBackground(pressable(on
                ? strokeBox(0x1FE8B04B, ACCENT, 16)
                : strokeBox(0x00000000, STROKE, 16)));
    }

    // ------------------------------------------------------------------ MIDI

    /**
     * One MIDI message with explicit fields (the server defaults an empty
     * body to note_on C4, which must never happen by accident).
     * Control-change bodies use the "value" key. Bg thread only.
     */
    private JSONObject sendMidi(String type, int note, int velocity,
                                int control, int value) {
        try {
            JSONObject request = new JSONObject()
                    .put("cmd", "midi")
                    .put("type", type)
                    .put("note", note)
                    .put("velocity", velocity)
                    .put("channel", 0);
            if ("control_change".equals(type)) {
                request.put("control", control).put("value", value);
            }
            return sendRequest(request);
        } catch (JSONException e) {
            return null;
        }
    }

    private void sendMidiAsync(String type, int note, int velocity) {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = sendMidi(type, note, velocity, 0, 0);
            if (reply != null && reply.has("error")) {
                String err = reply.optString("error");
                ui.post(() -> toast(err));
            }
        });
    }

    private void testChord() {
        if (!connected) return;
        bg.execute(() -> {
            int[] notes = new int[]{60, 64, 67, 72};
            for (int note : notes) {
                sendMidi("note_on", note, 85, 0, 0);
            }
            try {
                Thread.sleep(900);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
            for (int note : notes) {
                sendMidi("note_off", note, 0, 0, 0);
            }
        });
    }

    private void allNotesOff() {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = sendMidi("all_notes_off", 60, 0, 123, 0);
            ui.post(() -> {
                if (reply != null && reply.has("error")) {
                    toast(reply.optString("error"));
                } else if (reply != null) {
                    toast("All notes off");
                }
            });
        });
    }

    // ------------------------------------------------------------ soundfonts

    private void fetchSoundfonts() {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = sendRequest(req("cmd", "soundfonts"));
            if (reply != null) ui.post(() -> renderSoundfonts(reply));
        });
    }

    private String baseNameOf(String path) {
        if (path == null) return "";
        String p = path.replace('\\', '/');
        int slash = p.lastIndexOf('/');
        return slash >= 0 ? p.substring(slash + 1) : p;
    }

    private void renderSoundfonts(JSONObject reply) {
        if (soundfontsSection == null || sfList == null) return;
        JSONArray arr = reply == null ? null : reply.optJSONArray("soundfonts");
        if (arr == null || arr.length() == 0) {
            sfPaths.clear();
            sfLabels.clear();
            sfSizes.clear();
            soundfontsSection.setVisibility(View.GONE);
            return;
        }
        sfPaths.clear();
        sfLabels.clear();
        sfSizes.clear();
        for (int i = 0; i < arr.length(); i++) {
            Object entry = arr.opt(i);
            String path;
            String label;
            long size = 0;
            if (entry instanceof JSONObject) {
                JSONObject obj = (JSONObject) entry;
                path = obj.optString("path", "");
                label = obj.optString("name", "");
                if (path != null && !path.isEmpty() && obj.has("size")) {
                    size = obj.optLong("size", 0);
                }
            } else if (entry instanceof String) {
                path = (String) entry;
                label = "";
            } else {
                continue;
            }
            if (path == null || path.isEmpty()) continue;
            if (label == null || label.isEmpty()) label = baseNameOf(path);
            sfPaths.add(path);
            sfLabels.add(label);
            sfSizes.add(size);
        }
        if (sfPaths.isEmpty()) {
            soundfontsSection.setVisibility(View.GONE);
            return;
        }
        sfCurrent = reply.optString("current", null);
        boolean selectedKnown = false;
        if (sfSelected != null) {
            for (String p : sfPaths) {
                if (p.equals(sfSelected)) selectedKnown = true;
            }
        }
        if (!selectedKnown) {
            sfSelected = sfPaths.contains(sfCurrent) ? sfCurrent : sfPaths.get(0);
        }
        soundfontsSection.setVisibility(View.VISIBLE);
        renderSoundfontRows();
    }

    private void renderSoundfontRows() {
        if (sfList == null) return;
        sfList.removeAllViews();
        if (sfCurrentView != null) {
            sfCurrentView.setText(sfCurrent == null || sfCurrent.isEmpty()
                    ? "Current: unknown"
                    : "Current: " + baseNameOf(sfCurrent));
        }
        for (int i = 0; i < sfPaths.size(); i++) {
            final String path = sfPaths.get(i);
            boolean selected = path.equals(sfSelected);
            boolean current = path.equals(sfCurrent);
            String label = sfLabels.get(i);
            if (current) label = label + "  (current)";
            long size = sfSizes.get(i);
            if (size > 0) {
                label = label + "  \u00b7  "
                        + String.format(Locale.ROOT, "%.0f MB", size / 1048576.0);
            }
            TextView row = text(label, 12.5f, selected ? TEXT : 0xFFCFD3DE, true);
            row.setMaxLines(1);
            row.setEllipsize(TextUtils.TruncateAt.END);
            row.setPadding(dpi(12), dpi(10), dpi(12), dpi(10));
            row.setBackground(pressable(selected
                    ? strokeBox(0x1FE8B04B, ACCENT, 12)
                    : rounded(SURFACE_HIGH, 12)));
            row.setOnClickListener(v -> {
                haptic(v);
                sfSelected = path;
                renderSoundfontRows();
            });
            add(sfList, row, ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 0, 6);
        }
    }

    private void useSelectedSoundfont() {
        if (!connected || sfSelected == null) {
            toast("Select a soundfont first.");
            return;
        }
        final String path = sfSelected;
        bg.execute(() -> {
            JSONObject reply = null;
            try {
                reply = sendRequest(new JSONObject()
                        .put("cmd", "config").put("soundfont", path));
            } catch (JSONException ignored) {
                // literal key
            }
            final JSONObject r = reply;
            ui.post(() -> {
                if (r == null) {
                    toast("Could not change the soundfont.");
                } else if (r.has("error")) {
                    toast(r.optString("error"));
                } else {
                    sfCurrent = path;
                    renderSoundfontRows();
                    toast("Soundfont changed — piano restarting");
                }
            });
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
        if (!show) settingsOpen = false;
        updateScreenVisibility();
        ui.removeCallbacks(ticker);
        if (show) ui.post(ticker);
        if (!show) hideMediaControls();
        if (!show && statusSummary != null) {
            statusSummary.setText("");
            statusSummary.setVisibility(View.GONE);
        }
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
                    fetchSoundfonts();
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

    // ------------------------------------------------------------ HTTP helps

    private String httpBase() {
        String host;
        if (localIp != null && !localIp.isEmpty()) {
            host = localIp;
        } else if (wifiHotspotOn) {
            host = "10.42.0.1";
        } else {
            host = "piano.local";
        }
        return "http://" + host;
    }

    private String storedPin() {
        return panelPinStored == null ? "" : panelPinStored;
    }

    private void storePanelPin(String pin) {
        panelPinStored = pin == null ? "" : pin;
        try {
            getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                    .putString(PREF_PANEL_PIN, panelPinStored).apply();
        } catch (Exception ignored) { }
    }

    private void applyPinHeader(HttpURLConnection conn) {
        String pin = storedPin();
        if (pin != null && !pin.isEmpty()) {
            conn.setRequestProperty("X-Piano-Pin", pin);
        }
    }

    private String readSmallText(InputStream stream) {
        if (stream == null) return "";
        try {
            ByteArrayOutputStream buffer = new ByteArrayOutputStream();
            byte[] chunk = new byte[8192];
            int read;
            while ((read = stream.read(chunk)) >= 0) {
                buffer.write(chunk, 0, read);
                if (buffer.size() > 262144) break;
            }
            return new String(buffer.toByteArray(), StandardCharsets.UTF_8);
        } catch (Exception e) {
            return "";
        } finally {
            try { stream.close(); } catch (Exception ignored) { }
        }
    }

    private String httpErrorText(HttpURLConnection conn, int code) {
        String body = readSmallText(conn.getErrorStream());
        if (body == null || body.isEmpty()) {
            try {
                body = readSmallText(conn.getInputStream());
            } catch (Exception ignored) {
                body = "";
            }
        }
        try {
            JSONObject obj = new JSONObject(body);
            if (obj.has("error") && !obj.isNull("error")) {
                return obj.optString("error");
            }
        } catch (Exception ignored) { }
        return "HTTP " + code
                + (body != null && !body.isEmpty() ? ": " + body.trim() : "");
    }

    private long copyStream(InputStream in, OutputStream out) throws IOException {
        byte[] buffer = new byte[64 * 1024];
        long total = 0;
        int read;
        while ((read = in.read(buffer)) >= 0) {
            if (read > 0) {
                out.write(buffer, 0, read);
                total += read;
            }
        }
        out.flush();
        return total;
    }

    /**
     * Stream a picked file to the piano over HTTP. Bg thread only.
     * Returns null on success, otherwise an error message.
     */
    private String httpUpload(String path, String filename, Uri uri) {
        HttpURLConnection conn = null;
        try {
            String safeName = sanitizeFileName(filename);
            URL url = new URL(httpBase() + path);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(15000);
            conn.setReadTimeout(120000);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/octet-stream");
            conn.setRequestProperty("X-Filename", safeName);
            applyPinHeader(conn);

            InputStream in = getContentResolver().openInputStream(uri);
            if (in == null) return "Could not open the selected file.";

            long size = querySize(uri);
            OutputStream out;
            if (size > 0) {
                conn.setFixedLengthStreamingMode(size);
                out = conn.getOutputStream();
                copyStream(in, out);
                out.close();
                in.close();
            } else {
                // Provider gave no size: buffer it so Content-Length is exact
                // (the Pi's HTTP server requires a Content-Length).
                ByteArrayOutputStream buffer = new ByteArrayOutputStream();
                copyStream(in, buffer);
                in.close();
                byte[] bytes = buffer.toByteArray();
                conn.setFixedLengthStreamingMode(bytes.length);
                out = conn.getOutputStream();
                out.write(bytes);
                out.flush();
                out.close();
            }
            int code = conn.getResponseCode();
            if (code < 200 || code >= 300) {
                return httpErrorText(conn, code);
            }
            String body = readSmallText(conn.getInputStream());
            try {
                JSONObject obj = new JSONObject(body);
                if (obj.has("error") && !obj.isNull("error")) {
                    return obj.optString("error");
                }
            } catch (Exception ignored) { }
            return null;
        } catch (Exception e) {
            Log.w(TAG, "http upload failed", e);
            return e.getMessage() != null ? e.getMessage()
                    : e.getClass().getSimpleName();
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private String mimeForName(String name) {
        String lower = name == null ? "" : name.toLowerCase(Locale.ROOT);
        if (lower.endsWith(".mp3")) return "audio/mpeg";
        if (lower.endsWith(".flac")) return "audio/flac";
        if (lower.endsWith(".wav")) return "audio/x-wav";
        if (lower.endsWith(".ogg")) return "audio/ogg";
        if (lower.endsWith(".opus")) return "audio/opus";
        if (lower.endsWith(".m4a")) return "audio/mp4";
        if (lower.endsWith(".aac")) return "audio/aac";
        if (lower.endsWith(".zip")) return "application/zip";
        return "application/octet-stream";
    }

    /**
     * Download a file from the piano into the device Downloads folder.
     * Bg thread only. Returns null on success, otherwise an error message.
     */
    private String httpDownloadToDownloads(String path, String displayName) {
        HttpURLConnection conn = null;
        try {
            String name = sanitizeFileName(displayName);
            if (name.isEmpty()) name = "download";
            URL url = new URL(httpBase() + path);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(15000);
            conn.setReadTimeout(120000);
            applyPinHeader(conn);

            int code = conn.getResponseCode();
            if (code < 200 || code >= 300) {
                return httpErrorText(conn, code);
            }

            InputStream in = conn.getInputStream();
            if (Build.VERSION.SDK_INT >= 29) {
                Uri collection = MediaStore.Files.getContentUri("external");
                ContentValues values = new ContentValues();
                values.put(MediaStore.MediaColumns.DISPLAY_NAME, name);
                values.put(MediaStore.MediaColumns.MIME_TYPE, mimeForName(name));
                values.put(MediaStore.MediaColumns.RELATIVE_PATH,
                        Environment.DIRECTORY_DOWNLOADS);
                Uri dest = getContentResolver().insert(collection, values);
                if (dest == null) {
                    in.close();
                    return "Could not create the file in Downloads.";
                }
                try {
                    OutputStream out = getContentResolver().openOutputStream(dest);
                    if (out == null) throw new IOException("no output stream");
                    copyStream(in, out);
                    out.close();
                } catch (Exception e) {
                    try {
                        getContentResolver().delete(dest, null, null);
                    } catch (Exception ignored) { }
                    throw e;
                }
                in.close();
                return null;
            }

            File dir = getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS);
            if (dir == null) {
                dir = new File(getExternalFilesDir(null), "Download");
            }
            if (dir == null) dir = new File(getFilesDir(), "Download");
            if (!dir.exists()) dir.mkdirs();
            File dest = new File(dir, name);
            int counter = 2;
            while (dest.exists()) {
                int dot = name.lastIndexOf('.');
                String stem = dot > 0 ? name.substring(0, dot) : name;
                String ext = dot > 0 ? name.substring(dot) : "";
                dest = new File(dir, stem + " (" + counter + ")" + ext);
                counter++;
            }
            FileOutputStream out = new FileOutputStream(dest);
            copyStream(in, out);
            out.close();
            in.close();
            return null;
        } catch (Exception e) {
            Log.w(TAG, "http download failed", e);
            return e.getMessage() != null ? e.getMessage()
                    : e.getClass().getSimpleName();
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private String sanitizeFileName(String name) {
        if (name == null) return "";
        String base = name.replace('\\', '/');
        int slash = base.lastIndexOf('/');
        if (slash >= 0) base = base.substring(slash + 1);
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < base.length(); i++) {
            char c = base.charAt(i);
            if (c < 0x20 || c > 0x7E || c == '"' || c == '\r' || c == '\n') {
                sb.append('_');
            } else {
                sb.append(c);
            }
        }
        return sb.toString().trim();
    }

    private String queryDisplayName(Uri uri) {
        Cursor cursor = null;
        try {
            cursor = getContentResolver().query(uri,
                    new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null);
            if (cursor != null && cursor.moveToFirst()) {
                int idx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                if (idx >= 0) {
                    String value = cursor.getString(idx);
                    if (value != null && !value.isEmpty()) return value;
                }
            }
        } catch (Exception ignored) { } finally {
            if (cursor != null) cursor.close();
        }
        String segment = uri.getLastPathSegment();
        return segment == null || segment.isEmpty() ? "file" : segment;
    }

    private long querySize(Uri uri) {
        Cursor cursor = null;
        try {
            cursor = getContentResolver().query(uri,
                    new String[]{OpenableColumns.SIZE}, null, null, null);
            if (cursor != null && cursor.moveToFirst()) {
                int idx = cursor.getColumnIndex(OpenableColumns.SIZE);
                if (idx >= 0 && !cursor.isNull(idx)) {
                    return cursor.getLong(idx);
                }
            }
        } catch (Exception ignored) { } finally {
            if (cursor != null) cursor.close();
        }
        return -1;
    }

    private void pickFile(int requestCode, String mimeType) {
        Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType(mimeType);
        try {
            startActivityForResult(intent, requestCode);
        } catch (Exception e) {
            toast("No file picker available on this phone.");
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (resultCode != RESULT_OK || data == null || data.getData() == null) {
            return;
        }
        final Uri uri = data.getData();
        if (requestCode == REQ_SF) {
            bg.execute(() -> {
                String name = queryDisplayName(uri);
                String lower = name.toLowerCase(Locale.ROOT);
                if (!lower.endsWith(".sf2") && !lower.endsWith(".sf3")) {
                    ui.post(() -> toast("Pick a .sf2 or .sf3 soundfont file."));
                    return;
                }
                String err = httpUpload("/api/upload", name, uri);
                ui.post(() -> {
                    toast(err == null ? "Soundfont uploaded: " + name
                            : "Upload failed: " + err);
                    if (err == null) fetchSoundfonts();
                });
            });
        } else if (requestCode == REQ_MUSIC) {
            bg.execute(() -> {
                String name = queryDisplayName(uri);
                String err = httpUpload("/api/music/upload", name, uri);
                ui.post(() -> {
                    toast(err == null ? "Music uploaded: " + name
                            : "Upload failed: " + err);
                    if (err == null) refreshAll(false);
                });
            });
        }
    }

    // -------------------------------------------------------- settings screen

    private void showSettings(boolean show) {
        settingsOpen = show;
        updateScreenVisibility();
        if (show) {
            haptic(settingsScroll);
            fetchPadSettings();
            fetchLights();
        }
    }

    private void updateScreenVisibility() {
        if (controlPanel != null) {
            controlPanel.setVisibility(
                    connected && !settingsOpen ? View.VISIBLE : View.GONE);
        }
        if (connectScroll != null) {
            connectScroll.setVisibility(
                    connected ? View.GONE : View.VISIBLE);
        }
        if (settingsScroll != null) {
            settingsScroll.setVisibility(
                    connected && settingsOpen ? View.VISIBLE : View.GONE);
        }
    }

    private LinearLayout settingsCard() {
        LinearLayout card = column();
        card.setBackground(rounded(SURFACE, 20));
        card.setPadding(dpi(16), dpi(12), dpi(16), dpi(12));
        return card;
    }

    private EditText settingsInput(String hint, boolean numericPassword) {
        EditText input = new EditText(this);
        input.setHint(hint);
        input.setHintTextColor(0xFF6F7484);
        input.setTextColor(TEXT);
        input.setTextSize(14);
        input.setSingleLine(true);
        input.setInputType(numericPassword
                ? InputType.TYPE_CLASS_NUMBER
                        | InputType.TYPE_NUMBER_VARIATION_PASSWORD
                : InputType.TYPE_CLASS_TEXT);
        input.setBackground(rounded(SURFACE_HIGH, 14));
        input.setPadding(dpi(14), 0, dpi(14), 0);
        return input;
    }

    private TextView settingsButton(String label, boolean filled) {
        TextView button = pillButton(label, filled);
        button.setPadding(dpi(10), dpi(11), dpi(10), dpi(11));
        return button;
    }

    private ScrollView buildSettingsPanel() {
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setClipToPadding(false);

        LinearLayout root = column();
        root.setPadding(dpi(20), dpi(12), dpi(20), dpi(28));
        scroll.addView(root, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));

        TextView back = pillButton("BACK", false);
        back.setOnClickListener(v -> {
            haptic(v);
            showSettings(false);
        });
        root.addView(back, new LinearLayout.LayoutParams(dpi(92), dpi(42)));

        add(root, text("Panel settings", 22, TEXT, true),
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);
        TextView subtitle = text("Numpad keys, key lights and PINs on the piano.",
                12, MUTED, false);
        add(root, subtitle, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 4, 0, 0);

        // Numpad keys card
        LinearLayout keysCard = settingsCard();
        add(root, keysCard, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);
        keysCard.addView(eyebrow("NUMPAD KEYS"));
        keymapBox = column();
        add(keysCard, keymapBox, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);
        TextView keymapHint = text("Loading…", 12, MUTED, false);
        keymapBox.addView(keymapHint);
        keymapState = text("", 10.5f, MUTED, false);
        add(keysCard, keymapState, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        LinearLayout keymapButtons = row();
        add(keysCard, keymapButtons, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);
        TextView saveKeys = settingsButton("Save keys", true);
        saveKeys.setOnClickListener(v -> {
            haptic(v);
            savePadKeymap();
        });
        keymapButtons.addView(saveKeys, new LinearLayout.LayoutParams(
                0, dpi(44), 1f));
        TextView resetKeys = settingsButton("Reset keys", false);
        resetKeys.setOnClickListener(v -> {
            haptic(v);
            confirm("Reset keys",
                    "Restore the default numpad key map?",
                    "RESET",
                    this::resetPadKeymap);
        });
        LinearLayout.LayoutParams resetKeysLp = new LinearLayout.LayoutParams(
                0, dpi(44), 1f);
        resetKeysLp.setMargins(dpi(8), 0, 0, 0);
        keymapButtons.addView(resetKeys, resetKeysLp);

        // Lights card
        LinearLayout lightsCard = settingsCard();
        add(root, lightsCard, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);
        lightsCard.addView(eyebrow("KEY LIGHTS"));
        lightsState = text("Loading…", 11.5f, MUTED, false);
        add(lightsCard, lightsState, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);

        TextView paletteLabel = text("Colour", 10, MUTED, true);
        paletteLabel.setLetterSpacing(0.12f);
        add(lightsCard, paletteLabel, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);
        HorizontalScrollView paletteScroll = new HorizontalScrollView(this);
        paletteScroll.setHorizontalScrollBarEnabled(false);
        paletteScroll.setClipToPadding(false);
        paletteRow = row();
        paletteScroll.addView(paletteRow, new HorizontalScrollView.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        add(lightsCard, paletteScroll, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 6, 0, 0);
        buildPalette();

        lightsGrid = column();
        add(lightsCard, lightsGrid, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);
        buildLightsGrid();

        LinearLayout lightsRow1 = row();
        add(lightsCard, lightsRow1, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);
        TextView applyAll = settingsButton("Apply to all", true);
        applyAll.setOnClickListener(v -> {
            haptic(v);
            applyLightsAllCells();
        });
        lightsRow1.addView(applyAll, new LinearLayout.LayoutParams(
                0, dpi(44), 1f));
        TextView applyPerKey = settingsButton("Apply per-key", false);
        applyPerKey.setOnClickListener(v -> {
            haptic(v);
            applyLightsPerKey();
        });
        LinearLayout.LayoutParams applyPerKeyLp = new LinearLayout.LayoutParams(
                0, dpi(44), 1f);
        applyPerKeyLp.setMargins(dpi(8), 0, 0, 0);
        lightsRow1.addView(applyPerKey, applyPerKeyLp);

        LinearLayout lightsRow2 = row();
        add(lightsCard, lightsRow2, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        TextView lightsOff = settingsButton("All off", false);
        lightsOff.setOnClickListener(v -> {
            haptic(v);
            applyLightsAllOff();
        });
        lightsRow2.addView(lightsOff, new LinearLayout.LayoutParams(
                0, dpi(44), 1f));
        TextView lightsRestore = settingsButton("Re-apply saved", false);
        lightsRestore.setOnClickListener(v -> {
            haptic(v);
            restoreLights();
        });
        LinearLayout.LayoutParams lightsRestoreLp = new LinearLayout.LayoutParams(
                0, dpi(44), 1f);
        lightsRestoreLp.setMargins(dpi(8), 0, 0, 0);
        lightsRow2.addView(lightsRestore, lightsRestoreLp);
        TextView lightsRefresh = settingsButton("Refresh", false);
        lightsRefresh.setOnClickListener(v -> {
            haptic(v);
            fetchLights();
        });
        LinearLayout.LayoutParams lightsRefreshLp = new LinearLayout.LayoutParams(
                0, dpi(44), 1f);
        lightsRefreshLp.setMargins(dpi(8), 0, 0, 0);
        lightsRow2.addView(lightsRefresh, lightsRefreshLp);

        // PINs card
        LinearLayout pinsCard = settingsCard();
        add(root, pinsCard, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);
        pinsCard.addView(eyebrow("PINS"));

        padPinState = text("Pad PIN: …", 11.5f, MUTED, false);
        add(pinsCard, padPinState, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 10, 0, 0);
        LinearLayout padPinRow = row();
        add(pinsCard, padPinRow, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        padCodeInput = settingsInput("New pad PIN (4–12 digits)", true);
        padPinRow.addView(padCodeInput, new LinearLayout.LayoutParams(
                0, dpi(46), 1f));
        TextView setPadCode = settingsButton("Set", true);
        setPadCode.setOnClickListener(v -> {
            haptic(v);
            setPadCode();
        });
        LinearLayout.LayoutParams setPadCodeLp = new LinearLayout.LayoutParams(
                dpi(64), dpi(46));
        setPadCodeLp.setMargins(dpi(8), 0, 0, 0);
        padPinRow.addView(setPadCode, setPadCodeLp);
        TextView defaultPadCode = settingsButton("Use default", false);
        defaultPadCode.setOnClickListener(v -> {
            haptic(v);
            confirm("Use default pad PIN",
                    "The numpad PIN becomes the default 2327 again.",
                    "USE DEFAULT",
                    this::resetPadCode);
        });
        LinearLayout.LayoutParams defaultPadCodeLp = new LinearLayout.LayoutParams(
                dpi(104), dpi(46));
        defaultPadCodeLp.setMargins(dpi(8), 0, 0, 0);
        padPinRow.addView(defaultPadCode, defaultPadCodeLp);

        panelPinState = text("Panel PIN: …", 11.5f, MUTED, false);
        add(pinsCard, panelPinState, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 16, 0, 0);
        LinearLayout panelPinRow = row();
        add(pinsCard, panelPinRow, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        panelPinInput = settingsInput("New panel PIN (4–12 digits)", true);
        panelPinRow.addView(panelPinInput, new LinearLayout.LayoutParams(
                0, dpi(46), 1f));
        TextView setPanelPin = settingsButton("Set", true);
        setPanelPin.setOnClickListener(v -> {
            haptic(v);
            setPanelPin();
        });
        LinearLayout.LayoutParams setPanelPinLp = new LinearLayout.LayoutParams(
                dpi(64), dpi(46));
        setPanelPinLp.setMargins(dpi(8), 0, 0, 0);
        panelPinRow.addView(setPanelPin, setPanelPinLp);
        TextView disablePanelPin = settingsButton("Disable", false);
        disablePanelPin.setOnClickListener(v -> {
            haptic(v);
            confirm("Disable panel PIN",
                    "Anyone on the LAN can then change settings.",
                    "DISABLE",
                    this::disablePanelPin);
        });
        LinearLayout.LayoutParams disablePanelPinLp = new LinearLayout.LayoutParams(
                dpi(92), dpi(46));
        disablePanelPinLp.setMargins(dpi(8), 0, 0, 0);
        panelPinRow.addView(disablePanelPin, disablePanelPinLp);

        TextView enterPinLabel = text("Enter current panel PIN (stored on "
                + "this device for uploads/downloads)", 11, MUTED, false);
        enterPinLabel.setLineSpacing(dpi(2), 1f);
        add(pinsCard, enterPinLabel, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 16, 0, 0);
        LinearLayout enterPinRow = row();
        add(pinsCard, enterPinRow, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        panelPinEnterInput = settingsInput("Panel PIN", true);
        if (panelPinStored != null && !panelPinStored.isEmpty()) {
            panelPinEnterInput.setText(panelPinStored);
        }
        enterPinRow.addView(panelPinEnterInput, new LinearLayout.LayoutParams(
                0, dpi(46), 1f));
        TextView usePin = settingsButton("Use PIN", true);
        usePin.setOnClickListener(v -> {
            haptic(v);
            String pin = panelPinEnterInput.getText() == null ? ""
                    : panelPinEnterInput.getText().toString().trim();
            if (!isValidPin(pin)) {
                toast("PIN must be 4–12 digits.");
                return;
            }
            storePanelPin(pin);
            toast("Panel PIN stored on this device.");
        });
        LinearLayout.LayoutParams usePinLp = new LinearLayout.LayoutParams(
                dpi(92), dpi(46));
        usePinLp.setMargins(dpi(8), 0, 0, 0);
        enterPinRow.addView(usePin, usePinLp);

        return scroll;
    }

    private boolean isValidPin(String value) {
        if (value == null) return false;
        String pin = value.trim();
        if (pin.length() < 4 || pin.length() > 12) return false;
        for (int i = 0; i < pin.length(); i++) {
            if (!Character.isDigit(pin.charAt(i))) return false;
        }
        return true;
    }

    // ------------------------------------------------------------ pad keymap

    private ArrayAdapter<String> spinnerAdapter(List<String> labels) {
        return new ArrayAdapter<String>(this,
                android.R.layout.simple_spinner_item, labels) {
            @Override public View getView(int position, View convertView,
                                          ViewGroup parent) {
                View view = super.getView(position, convertView, parent);
                if (view instanceof TextView) {
                    ((TextView) view).setTextColor(TEXT);
                    ((TextView) view).setTextSize(13);
                }
                return view;
            }

            @Override public View getDropDownView(int position,
                                                  View convertView,
                                                  ViewGroup parent) {
                View view = super.getDropDownView(position, convertView, parent);
                view.setBackgroundColor(SURFACE_HIGH);
                if (view instanceof TextView) {
                    ((TextView) view).setTextColor(TEXT);
                    ((TextView) view).setTextSize(13);
                }
                return view;
            }
        };
    }

    private void fetchPadSettings() {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = sendRequest(req("cmd", "pad"));
            if (reply != null) ui.post(() -> renderPadSettings(reply));
        });
    }

    private void renderPadSettings(JSONObject pad) {
        if (keymapBox == null) return;
        keymapBox.removeAllViews();
        padKeySpinners.clear();
        padSpinnerActionIds.clear();

        if (pad == null || pad.has("error")) {
            TextView err = text("Could not load pad settings"
                    + (pad != null ? ": " + pad.optString("error") : "."),
                    12, MUTED, false);
            keymapBox.addView(err);
            if (padPinState != null) padPinState.setText("Pad PIN: unavailable");
            if (panelPinState != null) {
                panelPinState.setText("Panel PIN: unavailable");
            }
            return;
        }

        // Actions: [{"id","label"}...] (tolerate an {id:label} object too).
        List<String> actionIds = new ArrayList<>();
        List<String> actionLabels = new ArrayList<>();
        Object actionsObj = pad.opt("actions");
        try {
            if (actionsObj instanceof JSONArray) {
                JSONArray arr = (JSONArray) actionsObj;
                for (int i = 0; i < arr.length(); i++) {
                    JSONObject entry = arr.optJSONObject(i);
                    if (entry == null) continue;
                    String id = entry.optString("id", "");
                    if (id.isEmpty()) continue;
                    actionIds.add(id);
                    String label = entry.optString("label", id);
                    actionLabels.add(label.isEmpty() ? id : label);
                }
            } else if (actionsObj instanceof JSONObject) {
                JSONObject map = (JSONObject) actionsObj;
                java.util.Iterator<String> keys = map.keys();
                while (keys.hasNext()) {
                    String id = keys.next();
                    actionIds.add(id);
                    actionLabels.add(map.optString(id, id));
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "pad actions parse failed", e);
        }

        JSONObject keymap = pad.optJSONObject("keymap");
        JSONArray positions = pad.optJSONArray("positions");
        if (positions == null || positions.length() == 0) {
            TextView empty = text("No numpad positions reported.", 12, MUTED, false);
            keymapBox.addView(empty);
        } else {
            for (int i = 0; i < positions.length(); i++) {
                JSONObject pos = positions.optJSONObject(i);
                if (pos == null) continue;
                boolean fixed = pos.optBoolean("fixed", false);
                if (fixed) continue;
                String key = pos.optString("key", "");
                if (key.isEmpty()) continue;
                int posNum = pos.optInt("pos", i + 1);
                String label = pos.optString("label", key);

                LinearLayout row = row();
                TextView name = text(label + "  #" + posNum, 12, TEXT, true);
                name.setMaxLines(1);
                name.setEllipsize(TextUtils.TruncateAt.END);
                row.addView(name, new LinearLayout.LayoutParams(dpi(104),
                        ViewGroup.LayoutParams.WRAP_CONTENT));

                List<String> ids = new ArrayList<>();
                List<String> labels = new ArrayList<>();
                ids.add("");
                labels.add("\u2014");
                ids.addAll(actionIds);
                labels.addAll(actionLabels);

                Spinner spinner = new Spinner(this);
                spinner.setBackground(strokeBox(SURFACE_HIGH, STROKE, 10));
                spinner.setPadding(dpi(8), dpi(6), dpi(8), dpi(6));
                spinner.setTag(key);
                spinner.setAdapter(spinnerAdapter(labels));
                String current = keymap == null ? ""
                        : keymap.optString(key, "");
                int selected = ids.indexOf(current);
                spinner.setSelection(Math.max(0, selected));
                LinearLayout.LayoutParams spinnerLp = new LinearLayout.LayoutParams(
                        0, dpi(44), 1f);
                spinnerLp.setMargins(dpi(8), 0, 0, 0);
                row.addView(spinner, spinnerLp);

                padKeySpinners.add(spinner);
                padSpinnerActionIds.add(ids);
                add(keymapBox, row, ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 0, 4);
            }
        }

        JSONObject code = pad.optJSONObject("code");
        boolean customPin = code != null && code.optBoolean("custom", false);
        if (padPinState != null) {
            padPinState.setText(customPin
                    ? "Pad PIN: custom code set" : "Pad PIN: default (2327)");
        }
        JSONObject webPin = pad.optJSONObject("web_pin");
        if (panelPinState != null) {
            if (webPin != null && webPin.optBoolean("env", false)) {
                panelPinState.setText(
                        "Panel PIN: set via PIANO_WEB_PIN environment variable");
            } else if (webPin != null && webPin.optBoolean("set", false)) {
                panelPinState.setText("Panel PIN: set");
            } else {
                panelPinState.setText("Panel PIN: not set (open on the LAN)");
            }
        }
        if (keymapState != null) keymapState.setText("");
    }

    private void savePadKeymap() {
        if (!connected) return;
        try {
            JSONObject keymap = new JSONObject();
            for (int i = 0; i < padKeySpinners.size(); i++) {
                Spinner spinner = padKeySpinners.get(i);
                String key = String.valueOf(spinner.getTag());
                List<String> ids = padSpinnerActionIds.get(i);
                int selected = spinner.getSelectedItemPosition();
                String action = selected >= 0 && selected < ids.size()
                        ? ids.get(selected) : "";
                if (action != null && !action.isEmpty()) {
                    keymap.put(key, action);
                }
            }
            final JSONObject request = new JSONObject()
                    .put("cmd", "pad_keymap").put("keymap", keymap);
            bg.execute(() -> {
                JSONObject reply = sendRequest(request);
                ui.post(() -> {
                    if (reply == null) {
                        toast("Could not save the key map.");
                    } else if (reply.has("error")) {
                        toast(reply.optString("error"));
                    } else {
                        renderPadSettings(reply);
                        if (keymapState != null) {
                            keymapState.setText("Saved \u00b7 pad restarted locked");
                        }
                        toast("Numpad keys saved");
                    }
                });
            });
        } catch (JSONException e) {
            toast("Could not build the key map.");
        }
    }

    private void resetPadKeymap() {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = null;
            try {
                reply = sendRequest(new JSONObject()
                        .put("cmd", "pad_keymap").put("reset", true));
            } catch (JSONException ignored) { }
            final JSONObject r = reply;
            ui.post(() -> {
                if (r == null) {
                    toast("Could not reset the key map.");
                } else if (r.has("error")) {
                    toast(r.optString("error"));
                } else {
                    renderPadSettings(r);
                    if (keymapState != null) {
                        keymapState.setText("Defaults restored");
                    }
                    toast("Default keys restored");
                }
            });
        });
    }

    private void setPadCode() {
        if (!connected) return;
        String code = padCodeInput == null || padCodeInput.getText() == null
                ? "" : padCodeInput.getText().toString().trim();
        if (!isValidPin(code)) {
            toast("Pad PIN must be 4\u201312 digits.");
            return;
        }
        bg.execute(() -> {
            JSONObject reply = null;
            try {
                reply = sendRequest(new JSONObject()
                        .put("cmd", "pad_code").put("code", code));
            } catch (JSONException ignored) { }
            final JSONObject r = reply;
            ui.post(() -> {
                if (r == null) {
                    toast("Could not set the pad PIN.");
                } else if (r.has("error")) {
                    toast(r.optString("error"));
                } else {
                    if (padCodeInput != null) padCodeInput.setText("");
                    if (padPinState != null) {
                        padPinState.setText("Pad PIN: custom code set");
                    }
                    toast("Pad PIN saved \u00b7 pad locked");
                }
            });
        });
    }

    private void resetPadCode() {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = null;
            try {
                reply = sendRequest(new JSONObject()
                        .put("cmd", "pad_code").put("reset", true));
            } catch (JSONException ignored) { }
            final JSONObject r = reply;
            ui.post(() -> {
                if (r == null) {
                    toast("Could not reset the pad PIN.");
                } else if (r.has("error")) {
                    toast(r.optString("error"));
                } else {
                    if (padPinState != null) {
                        padPinState.setText("Pad PIN: default (2327)");
                    }
                    toast("Default pad PIN restored \u00b7 pad locked");
                }
            });
        });
    }

    private void setPanelPin() {
        if (!connected) return;
        String pin = panelPinInput == null || panelPinInput.getText() == null
                ? "" : panelPinInput.getText().toString().trim();
        if (!isValidPin(pin)) {
            toast("Panel PIN must be 4\u201312 digits.");
            return;
        }
        bg.execute(() -> {
            JSONObject reply = null;
            try {
                reply = sendRequest(new JSONObject()
                        .put("cmd", "web_pin").put("pin", pin));
            } catch (JSONException ignored) { }
            final JSONObject r = reply;
            ui.post(() -> {
                if (r == null) {
                    toast("Could not set the panel PIN.");
                } else if (r.has("error")) {
                    toast(r.optString("error"));
                } else {
                    storePanelPin(pin);
                    if (panelPinInput != null) panelPinInput.setText("");
                    if (panelPinEnterInput != null) {
                        panelPinEnterInput.setText(pin);
                    }
                    if (panelPinState != null) {
                        panelPinState.setText("Panel PIN: set");
                    }
                    toast("Panel PIN saved \u00b7 this device is authorised");
                }
            });
        });
    }

    private void disablePanelPin() {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = null;
            try {
                reply = sendRequest(new JSONObject()
                        .put("cmd", "web_pin").put("reset", true));
            } catch (JSONException ignored) { }
            final JSONObject r = reply;
            ui.post(() -> {
                if (r == null) {
                    toast("Could not disable the panel PIN.");
                } else if (r.has("error")) {
                    toast(r.optString("error"));
                } else {
                    storePanelPin("");
                    if (panelPinState != null) {
                        panelPinState.setText(
                                "Panel PIN: not set (open on the LAN)");
                    }
                    toast("Panel PIN disabled");
                }
            });
        });
    }

    // ------------------------------------------------------------------ lights

    private void buildPalette() {
        if (paletteRow == null) return;
        paletteRow.removeAllViews();
        paletteSwatches.clear();
        paletteRgbs.clear();
        String[] names = new String[]{"White", "Yellow", "Green", "Terracotta",
                "Red", "Orange", "Blue", "Purple", "Pink", "Cyan", "Off"};
        int[][] colors = new int[][]{
                {255, 255, 255}, {255, 213, 74}, {95, 211, 154},
                {201, 111, 74}, {240, 80, 80}, {245, 140, 50},
                {106, 170, 255}, {170, 120, 255}, {245, 150, 200},
                {90, 220, 230}, {0, 0, 0}};
        for (int i = 0; i < names.length; i++) {
            final int index = i;
            final int[] rgb = colors[i];
            paletteRgbs.add(rgb);
            LinearLayout cell = column();
            TextView swatch = text("", 10, TEXT, true);
            swatch.setGravity(Gravity.CENTER);
            TextView label = text(names[i], 8.5f, MUTED, false);
            label.setGravity(Gravity.CENTER);
            cell.addView(swatch, new LinearLayout.LayoutParams(dpi(34), dpi(34)));
            LinearLayout.LayoutParams labelLp = new LinearLayout.LayoutParams(
                    dpi(44), ViewGroup.LayoutParams.WRAP_CONTENT);
            labelLp.setMargins(0, dpi(3), 0, 0);
            cell.addView(label, labelLp);
            LinearLayout.LayoutParams cellLp = new LinearLayout.LayoutParams(
                    dpi(48), ViewGroup.LayoutParams.WRAP_CONTENT);
            if (i > 0) cellLp.setMargins(dpi(6), 0, 0, 0);
            paletteRow.addView(cell, cellLp);
            paletteSwatches.add(swatch);
            cell.setOnClickListener(v -> {
                haptic(v);
                chosenPaletteIndex = index;
                chosenRgb = new int[]{rgb[0], rgb[1], rgb[2]};
                updatePaletteHighlight();
            });
        }
        updatePaletteHighlight();
    }

    private int argbOf(int[] rgb) {
        int r = Math.max(0, Math.min(255, rgb == null || rgb.length < 1 ? 0 : rgb[0]));
        int g = Math.max(0, Math.min(255, rgb == null || rgb.length < 2 ? 0 : rgb[1]));
        int b = Math.max(0, Math.min(255, rgb == null || rgb.length < 3 ? 0 : rgb[2]));
        return 0xFF000000 | (r << 16) | (g << 8) | b;
    }

    private void updatePaletteHighlight() {
        for (int i = 0; i < paletteSwatches.size(); i++) {
            boolean selected = i == chosenPaletteIndex;
            paletteSwatches.get(i).setBackground(strokeBox(
                    argbOf(paletteRgbs.get(i)), selected ? ACCENT : STROKE, 8));
        }
    }

    private void buildLightsGrid() {
        if (lightsGrid == null) return;
        lightsGrid.removeAllViews();
        for (int rowIndex = 0; rowIndex < 6; rowIndex++) {
            LinearLayout row = row();
            for (int col = 0; col < 4; col++) {
                final int led = rowIndex * 4 + col;
                TextView cell = text(String.valueOf(led + 1), 10, MUTED, true);
                cell.setGravity(Gravity.CENTER);
                cell.setBackground(strokeBox(0xFF2A2D36, STROKE, 8));
                LinearLayout.LayoutParams cellLp = new LinearLayout.LayoutParams(
                        0, dpi(44), 1f);
                if (col > 0) cellLp.setMargins(dpi(6), 0, 0, 0);
                row.addView(cell, cellLp);
                ledCells[led] = cell;
                cell.setOnClickListener(v -> {
                    haptic(v);
                    int[] rgb = new int[]{chosenRgb[0], chosenRgb[1], chosenRgb[2]};
                    paintedLeds.put(led, rgb);
                    setCellColor(led, rgb);
                    if (lightsState != null) {
                        lightsState.setText(
                                "Unsaved colours \u2014 tap \u201cApply per-key\u201d.");
                    }
                });
            }
            LinearLayout.LayoutParams rowLp = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT);
            if (rowIndex > 0) rowLp.setMargins(0, dpi(6), 0, 0);
            lightsGrid.addView(row, rowLp);
        }
    }

    private int textOnColor(int[] rgb) {
        if (rgb == null || rgb.length < 3) return MUTED;
        int luminance = (rgb[0] * 299 + rgb[1] * 587 + rgb[2] * 114) / 1000;
        return luminance > 150 ? 0xFF17120A : 0xFFB9BECB;
    }

    private void setCellColor(int led, int[] rgb) {
        if (led < 0 || led >= ledCells.length) return;
        TextView cell = ledCells[led];
        if (cell == null) return;
        cell.setBackground(strokeBox(argbOf(rgb), STROKE, 8));
        cell.setTextColor(textOnColor(rgb));
    }

    private void fetchLights() {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = sendRequest(req("cmd", "pad_lights"));
            if (reply != null) ui.post(() -> renderLights(reply));
        });
    }

    private void renderLights(JSONObject resp) {
        if (lightsState == null) return;
        if (resp == null) {
            lightsAvailable = false;
            lightsState.setText("Lights unavailable (no response).");
            return;
        }
        lightsAvailable = resp.optBoolean("available", false);
        JSONArray leds = resp.optJSONArray("leds");
        if (leds != null) {
            for (int i = 0; i < leds.length(); i++) {
                JSONObject led = leds.optJSONObject(i);
                if (led == null) continue;
                int id = led.optInt("id", i);
                int[] rgb = new int[]{led.optInt("r", 0), led.optInt("g", 0),
                        led.optInt("b", 0)};
                setCellColor(id, rgb);
            }
        }
        if (!lightsAvailable) {
            String extra = resp.has("error") && !resp.isNull("error")
                    ? ": " + resp.optString("error") : "";
            lightsState.setText("Numpad not connected" + extra + ".");
        } else if (resp.has("error") && !resp.isNull("error")) {
            lightsState.setText("Lights: " + resp.optString("error"));
        } else {
            int count = leds == null ? 0 : leds.length();
            lightsState.setText("Connected \u00b7 " + count + " keys"
                    + (resp.optBoolean("saved", false) ? " \u00b7 saved colours" : ""));
        }
    }

    private void sendLightsSet(JSONObject body, final String doneMessage) {
        if (!connected) {
            toast("Not connected.");
            return;
        }
        if (!lightsAvailable) {
            toast("Numpad not connected.");
            return;
        }
        bg.execute(() -> {
            JSONObject reply = null;
            try {
                JSONObject request = new JSONObject().put("cmd", "pad_lights_set");
                java.util.Iterator<String> keys = body.keys();
                while (keys.hasNext()) {
                    String key = keys.next();
                    request.put(key, body.opt(key));
                }
                reply = sendRequest(request);
            } catch (JSONException ignored) { }
            final JSONObject r = reply;
            ui.post(() -> {
                if (r == null) {
                    toast("Could not apply the lights.");
                } else if (r.has("leds") || r.has("available")) {
                    renderLights(r);
                }
                if (r != null && r.has("error") && !r.has("leds")) {
                    toast(r.optString("error"));
                } else if (r != null) {
                    toast(doneMessage);
                }
            });
        });
    }

    private JSONArray rgbArray(int[] rgb) {
        JSONArray arr = new JSONArray();
        arr.put(rgb[0]).put(rgb[1]).put(rgb[2]);
        return arr;
    }

    private void applyLightsAllCells() {
        try {
            JSONObject body = new JSONObject()
                    .put("all", rgbArray(chosenRgb));
            paintedLeds.clear();
            for (int led = 0; led < ledCells.length; led++) {
                setCellColor(led, chosenRgb);
            }
            sendLightsSet(body, "Lights applied to all keys");
        } catch (JSONException ignored) { }
    }

    private void applyLightsPerKey() {
        if (paintedLeds.isEmpty()) {
            toast("Tap a colour, then tap keys to paint them first.");
            return;
        }
        try {
            JSONObject leds = new JSONObject();
            for (Map.Entry<Integer, int[]> entry : paintedLeds.entrySet()) {
                leds.put(String.valueOf(entry.getKey()), rgbArray(entry.getValue()));
            }
            JSONObject body = new JSONObject().put("leds", leds);
            paintedLeds.clear();
            sendLightsSet(body, "Per-key colours applied");
        } catch (JSONException ignored) { }
    }

    private void applyLightsAllOff() {
        try {
            JSONObject body = new JSONObject().put("all", rgbArray(new int[]{0, 0, 0}));
            paintedLeds.clear();
            for (int led = 0; led < ledCells.length; led++) {
                setCellColor(led, new int[]{0, 0, 0});
            }
            sendLightsSet(body, "Lights off");
        } catch (JSONException ignored) { }
    }

    private void restoreLights() {
        try {
            JSONObject body = new JSONObject().put("restore", true);
            paintedLeds.clear();
            sendLightsSet(body, "Saved colours restored");
        } catch (JSONException ignored) { }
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

    private void rebuildHistoryChips(List<IdName> history) {
        if (historyRow == null || historySection == null) return;
        historyRow.removeAllViews();
        if (history == null || history.isEmpty()) {
            historySection.setVisibility(View.GONE);
            return;
        }
        historySection.setVisibility(View.VISIBLE);
        for (IdName item : history) {
            TextView chip = text(item.name.isEmpty() ? ("Track " + item.id)
                    : item.name, 11.5f, 0xFFAFB4C2, true);
            chip.setLetterSpacing(0.02f);
            chip.setPadding(dpi(13), dpi(8), dpi(13), dpi(8));
            chip.setBackground(pressable(rounded(SURFACE_HIGH, 18)));
            final int trackId = item.id;
            final String trackName = item.name;
            chip.setOnClickListener(v -> {
                haptic(v);
                Track found = null;
                for (Track t : allTracks) {
                    if (t.id == trackId) {
                        found = t;
                        break;
                    }
                }
                selectTrack(found != null ? found
                        : new Track(trackId, trackName, ""));
            });
            add(historyRow, chip, ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 8, 0);
        }
    }

    /** Styled dialog box (matches confirm()); returns the dialog. */
    private AlertDialog showBoxDialog(LinearLayout box) {
        AlertDialog dialog = new AlertDialog.Builder(this)
                .setView(box).create();
        if (dialog.getWindow() != null) {
            dialog.getWindow().setBackgroundDrawable(
                    new ColorDrawable(Color.TRANSPARENT));
        }
        dialog.show();
        return dialog;
    }

    private TextView dialogActionButton(String label, boolean filled) {
        TextView button = text(label, 12, filled ? ACCENT_INK : TEXT, true);
        button.setLetterSpacing(0.08f);
        button.setGravity(Gravity.CENTER);
        button.setPadding(dpi(12), dpi(11), dpi(12), dpi(11));
        button.setBackground(pressable(filled
                ? rounded(ACCENT, 14)
                : rounded(SURFACE_HIGH, 14)));
        return button;
    }

    private void showTrackActions(final Track track) {
        if (track == null || !connected) return;
        LinearLayout box = column();
        box.setBackground(rounded(0xFF1A1D26, 20));
        box.setPadding(dpi(22), dpi(20), dpi(22), dpi(14));

        TextView title = text(track.name, 16, TEXT, true);
        title.setMaxLines(2);
        title.setEllipsize(TextUtils.TruncateAt.END);
        box.addView(title);
        TextView subtitle = text(track.folder.isEmpty() ? "Top level"
                : track.folder, 11.5f, MUTED, false);
        add(box, subtitle, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 4, 0, 12);

        final AlertDialog dialog = showBoxDialog(box);
        Runnable dismiss = () -> {
            try { dialog.dismiss(); } catch (Exception ignored) { }
        };

        TextView playNow = dialogActionButton("Play now", true);
        playNow.setOnClickListener(v -> {
            haptic(v);
            dismiss.run();
            selectTrack(track);
        });
        add(box, playNow, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 0, 8);

        TextView playNext = dialogActionButton("Play next", false);
        playNext.setOnClickListener(v -> {
            haptic(v);
            dismiss.run();
            queueInsertNext(track.id);
        });
        add(box, playNext, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 0, 8);

        TextView addQueue = dialogActionButton("Add to queue", false);
        addQueue.setOnClickListener(v -> {
            haptic(v);
            dismiss.run();
            queueAdd(track.id);
        });
        add(box, addQueue, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 0, 8);

        TextView download = dialogActionButton("Download", false);
        download.setOnClickListener(v -> {
            haptic(v);
            dismiss.run();
            downloadTrackFile(track);
        });
        add(box, download, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 0, 8);

        TextView delete = dialogActionButton("Delete", false);
        delete.setTextColor(0xFFFF9D94);
        delete.setOnClickListener(v -> {
            haptic(v);
            dismiss.run();
            confirm("Delete track",
                    "Delete \u201c" + track.name + "\u201d from the piano?",
                    "DELETE",
                    () -> deleteTrack(track));
        });
        add(box, delete, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 0, 8);

        TextView cancel = dialogActionButton("Cancel", false);
        cancel.setOnClickListener(v -> {
            haptic(v);
            dismiss.run();
        });
        add(box, cancel, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 0, 0, 0);
    }

    private void downloadTrackFile(final Track track) {
        if (!connected || track == null) return;
        String fileName = track.path != null && !track.path.isEmpty()
                ? baseNameOf(track.path)
                : track.name + ".mp3";
        final String name = fileName;
        bg.execute(() -> {
            String err = httpDownloadToDownloads(
                    "/api/music/download?id=" + track.id, name);
            ui.post(() -> toast(err == null
                    ? "Saved " + name + " to Downloads"
                    : "Download failed: " + err));
        });
    }

    // ------------------------------------------------------------ queue dialog

    private void showQueueDialog() {
        if (!connected) return;
        LinearLayout box = column();
        box.setBackground(rounded(0xFF1A1D26, 20));
        box.setPadding(dpi(22), dpi(20), dpi(22), dpi(14));

        box.addView(text("Queue", 17, TEXT, true));

        queueDialogList = column();
        ScrollView scroll = new ScrollView(this);
        scroll.addView(queueDialogList, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        LinearLayout.LayoutParams scrollLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dpi(300));
        scrollLp.setMargins(0, dpi(12), 0, 0);
        box.addView(scroll, scrollLp);

        LinearLayout buttons = row();
        add(box, buttons, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);
        TextView save = pillButton("SAVE QUEUE", true);
        save.setOnClickListener(v -> {
            haptic(v);
            promptQueueName();
        });
        buttons.addView(save, new LinearLayout.LayoutParams(0, dpi(44), 1f));
        TextView clear = pillButton("CLEAR", false);
        clear.setOnClickListener(v -> {
            haptic(v);
            clearQueue();
        });
        LinearLayout.LayoutParams clearLp = new LinearLayout.LayoutParams(
                0, dpi(44), 1f);
        clearLp.setMargins(dpi(8), 0, 0, 0);
        buttons.addView(clear, clearLp);
        TextView close = pillButton("CLOSE", false);
        close.setOnClickListener(v -> {
            haptic(v);
            if (queueDialog != null) queueDialog.dismiss();
        });
        LinearLayout.LayoutParams closeLp = new LinearLayout.LayoutParams(
                0, dpi(44), 1f);
        closeLp.setMargins(dpi(8), 0, 0, 0);
        buttons.addView(close, closeLp);

        queueDialog = showBoxDialog(box);
        final AlertDialog dialog = queueDialog;
        dialog.setOnDismissListener(d -> {
            if (queueDialog == dialog) {
                queueDialog = null;
                queueDialogList = null;
            }
        });
        rebuildQueueDialogList();
    }

    private void rebuildQueueDialogList() {
        if (queueDialogList == null) return;
        queueDialogList.removeAllViews();
        if (queueItems.isEmpty()) {
            TextView empty = text("Queue is empty.", 12.5f, MUTED, false);
            queueDialogList.addView(empty);
            return;
        }
        for (int i = 0; i < queueItems.size(); i++) {
            final int pos = i;
            IdName item = queueItems.get(i);
            LinearLayout row = row();
            row.setPadding(0, dpi(6), 0, dpi(6));

            TextView index = text(String.format(Locale.ROOT, "%02d", i + 1),
                    10.5f, MUTED, true);
            index.setGravity(Gravity.CENTER);
            row.addView(index, new LinearLayout.LayoutParams(dpi(28),
                    ViewGroup.LayoutParams.WRAP_CONTENT));

            String label = item.name.isEmpty()
                    ? "Track " + item.id : item.name;
            TextView name = text(label, 13, TEXT, true);
            name.setMaxLines(1);
            name.setEllipsize(TextUtils.TruncateAt.END);
            LinearLayout.LayoutParams nameLp = new LinearLayout.LayoutParams(
                    0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
            nameLp.setMargins(dpi(8), 0, dpi(8), 0);
            row.addView(name, nameLp);

            TextView up = queueIconButton("\u2191");
            up.setOnClickListener(v -> {
                haptic(v);
                if (pos > 0 && pos < queueItems.size()) queueMove(pos, pos - 1);
            });
            row.addView(up, new LinearLayout.LayoutParams(dpi(38), dpi(38)));

            TextView down = queueIconButton("\u2193");
            down.setOnClickListener(v -> {
                haptic(v);
                if (pos >= 0 && pos < queueItems.size() - 1) {
                    queueMove(pos, pos + 1);
                }
            });
            LinearLayout.LayoutParams downLp = new LinearLayout.LayoutParams(
                    dpi(38), dpi(38));
            downLp.setMargins(dpi(6), 0, 0, 0);
            row.addView(down, downLp);

            TextView remove = queueIconButton("\u2715");
            remove.setTextColor(0xFFFF9D94);
            remove.setOnClickListener(v -> {
                haptic(v);
                if (pos >= 0 && pos < queueItems.size()) queueRemoveAt(pos);
            });
            LinearLayout.LayoutParams removeLp = new LinearLayout.LayoutParams(
                    dpi(38), dpi(38));
            removeLp.setMargins(dpi(6), 0, 0, 0);
            row.addView(remove, removeLp);

            queueDialogList.addView(row);
        }
    }

    private TextView queueIconButton(String glyph) {
        TextView button = text(glyph, 14, TEXT, true);
        button.setGravity(Gravity.CENTER);
        button.setBackground(pressable(rounded(SURFACE_HIGH, 10)));
        return button;
    }

    private interface TextInputCallback {
        void onText(String text);
    }

    private void promptQueueName() {
        LinearLayout box = column();
        box.setBackground(rounded(0xFF1A1D26, 20));
        box.setPadding(dpi(22), dpi(20), dpi(22), dpi(14));
        box.addView(text("Save queue", 17, TEXT, true));
        TextView message = text("Folder name (blank for a timestamp). "
                + "Copies of the queued files are saved on the piano.",
                12.5f, MUTED, false);
        message.setLineSpacing(dpi(3), 1f);
        add(box, message, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);

        final EditText input = new EditText(this);
        input.setHint("Queue name");
        input.setHintTextColor(0xFF6F7484);
        input.setTextColor(TEXT);
        input.setTextSize(14);
        input.setSingleLine(true);
        input.setInputType(InputType.TYPE_CLASS_TEXT);
        input.setBackground(rounded(SURFACE_HIGH, 12));
        input.setPadding(dpi(14), dpi(11), dpi(14), dpi(11));
        add(box, input, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);

        LinearLayout buttons = row();
        buttons.setGravity(Gravity.END);
        add(box, buttons, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 14, 0, 0);
        final AlertDialog dialog = showBoxDialog(box);
        TextView cancel = pillButton("CANCEL", false);
        TextView save = pillButton("SAVE", true);
        buttons.addView(cancel);
        add(buttons, save, ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 10, 0, 0, 0);
        cancel.setOnClickListener(v -> dialog.dismiss());
        save.setOnClickListener(v -> {
            final String name = input.getText() == null
                    ? "" : input.getText().toString().trim();
            dialog.dismiss();
            saveQueue(name);
        });
    }

    private void saveQueue(final String name) {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject snap = sendMusic("queue_save", null, name);
            if (snap != null) {
                ui.post(() -> {
                    applyMusic(snap);
                    rebuildQueueDialogList();
                    if (snap.has("folder")) {
                        toast("Queue saved (" + snap.optInt("count", 0)
                                + " tracks)");
                    }
                });
            }
        });
    }

    // --------------------------------------------------------- system actions

    private void serviceAction(final String action) {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = sendRequest(req("cmd", "service", "action", action));
            ui.post(() -> {
                if (reply != null && reply.optBoolean("ok")) {
                    toast("Service " + action + " requested");
                } else if (reply != null && reply.has("error")) {
                    toast(reply.optString("error"));
                } else {
                    toast("Service " + action + " failed.");
                }
            });
        });
    }

    private void toggleHotspot() {
        if (!connected) return;
        toast("Toggling hotspot…");
        bg.execute(() -> {
            // Any action is ignored server-side (always toggles); send bare cmd.
            JSONObject reply = sendRequest(req("cmd", "wifi"));
            ui.post(() -> {
                if (reply != null && reply.optBoolean("started")) {
                    toast("WiFi hotspot toggled — join \u201cPiano\u201d, then "
                            + "piano.local or 10.42.0.1");
                } else if (reply != null && reply.has("error")) {
                    toast(reply.optString("error"));
                } else {
                    toast("WiFi hotspot helper not available on this Pi yet");
                }
            });
        });
    }

    private void checkForUpdates() {
        if (!connected) return;
        bg.execute(() -> {
            JSONObject reply = sendRequest(req("cmd", "update"));
            ui.post(() -> {
                if (reply != null && reply.optBoolean("started")) {
                    toast("Update started — services will restart");
                } else if (reply != null && reply.has("error")) {
                    toast(reply.optString("error"));
                } else {
                    toast("Self-update helper not available on this Pi yet");
                }
            });
        });
    }

    private void downloadBackup() {
        if (!connected) return;
        toast("Downloading backup…");
        bg.execute(() -> {
            String err = httpDownloadToDownloads(
                    "/api/backup", "piano-backup.zip");
            ui.post(() -> toast(err == null
                    ? "Saved piano-backup.zip to Downloads"
                    : "Backup failed: " + err));
        });
    }

    /** Generic title + body dialog with a Close button. Returns body view. */
    private TextView showInfoDialog(String title, String body) {
        LinearLayout box = column();
        box.setBackground(rounded(0xFF1A1D26, 20));
        box.setPadding(dpi(22), dpi(20), dpi(22), dpi(14));
        box.addView(text(title, 17, TEXT, true));

        TextView bodyView = text(body, 12, TEXT, false);
        bodyView.setLineSpacing(dpi(3), 1f);
        bodyView.setTextIsSelectable(true);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(bodyView, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        LinearLayout.LayoutParams scrollLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dpi(320));
        scrollLp.setMargins(0, dpi(10), 0, 0);
        box.addView(scroll, scrollLp);

        LinearLayout buttons = row();
        buttons.setGravity(Gravity.END);
        add(box, buttons, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);
        final AlertDialog dialog = showBoxDialog(box);
        TextView close = pillButton("CLOSE", true);
        close.setOnClickListener(v -> dialog.dismiss());
        buttons.addView(close);
        return bodyView;
    }

    private String formatHealth(JSONObject h) {
        if (h == null) return "Health unavailable (no response).";
        if (h.has("error") && !h.isNull("error") && !h.has("piano_service")) {
            return "Health unavailable: " + h.optString("error");
        }
        StringBuilder sb = new StringBuilder();
        sb.append("piano service: ").append(h.optString("piano_service", "?"))
                .append("    pad service: ").append(h.optString("pad_service", "?"))
                .append("    web service: ").append(h.optString("web_service", "?"))
                .append('\n');
        sb.append("numpad: ");
        if (h.has("pad_connected") && !h.isNull("pad_connected")
                && h.optBoolean("pad_connected", false)) {
            sb.append("connected (").append(h.optString("pad_node", "?")).append(')');
        } else {
            sb.append("not connected");
        }
        sb.append("    pad: ");
        if (h.isNull("pad_locked")) {
            sb.append('?');
        } else {
            sb.append(h.optBoolean("pad_locked", false) ? "locked" : "unlocked");
        }
        sb.append("    hotspot: ")
                .append(h.optBoolean("wifi_hotspot", false)
                        ? "on (Piano @ 10.42.0.1)" : "off")
                .append("    pad PIN: ")
                .append(h.optBoolean("pad_code_custom", false) ? "custom" : "default 2327")
                .append("    panel PIN: ")
                .append(h.optBoolean("web_pin_set", false) ? "set" : "not set")
                .append('\n');
        sb.append("power: ").append(h.optString("power", "?"))
                .append("    volume keys: ").append(h.optString("volume_mode", "?"))
                .append("    lights saved: ")
                .append(h.optBoolean("lights_saved", false) ? "yes" : "no")
                .append('\n');
        sb.append("tracks: ").append(h.optInt("music_tracks", 0))
                .append(h.optBoolean("music_playing", false) ? " (playing)" : "")
                .append('\n');
        sb.append("soundfont: ").append(h.optString("soundfont", "?"))
                .append("    gain: ").append(h.optDouble("gain", -1))
                .append("    volume: ").append(h.optInt("sink_volume", -1)).append('%')
                .append('\n');
        sb.append("disk free: ")
                .append(h.isNull("disk_free_mb") ? "?"
                        : h.optInt("disk_free_mb", 0) + " MB")
                .append(" / ")
                .append(h.isNull("disk_total_mb") ? "?"
                        : h.optInt("disk_total_mb", 0) + " MB")
                .append("    CPU temp: ")
                .append(h.isNull("cpu_temp_c") ? "?"
                        : h.optDouble("cpu_temp_c", 0) + " \u00b0C")
                .append("    panel uptime: ")
                .append(h.optLong("uptime_s", 0) / 60).append(" min");
        return sb.toString();
    }

    private void showHealthDialog() {
        if (!connected) return;
        final TextView bodyView = showInfoDialog("Health", "Loading…");
        bg.execute(() -> {
            JSONObject reply = sendRequest(req("cmd", "health"));
            final String text = formatHealth(reply);
            ui.post(() -> bodyView.setText(text));
        });
    }

    private void showLogDialog() {
        LinearLayout box = column();
        box.setBackground(rounded(0xFF1A1D26, 20));
        box.setPadding(dpi(22), dpi(20), dpi(22), dpi(14));
        box.addView(text("Piano log", 17, TEXT, true));

        final TextView bodyView = text(
                latestLog == null || latestLog.isEmpty()
                        ? "No log lines yet." : latestLog,
                11, TEXT, false);
        bodyView.setLineSpacing(dpi(3), 1f);
        bodyView.setTextIsSelectable(true);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(bodyView, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        LinearLayout.LayoutParams scrollLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dpi(320));
        scrollLp.setMargins(0, dpi(10), 0, 0);
        box.addView(scroll, scrollLp);

        LinearLayout buttons = row();
        buttons.setGravity(Gravity.END);
        add(box, buttons, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);
        final AlertDialog dialog = showBoxDialog(box);
        TextView refresh = pillButton("REFRESH", false);
        refresh.setOnClickListener(v -> {
            haptic(v);
            if (!connected) return;
            bg.execute(() -> {
                JSONObject state = sendRequest(req("cmd", "state"));
                ui.post(() -> {
                    if (state != null) applyState(state);
                    bodyView.setText(latestLog == null || latestLog.isEmpty()
                            ? "No log lines yet." : latestLog);
                });
            });
        });
        buttons.addView(refresh);
        TextView close = pillButton("CLOSE", true);
        close.setOnClickListener(v -> dialog.dismiss());
        add(buttons, close, ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 10, 0, 0, 0);
    }

    // -------------------------------------------------------- library health

    private String formatLibraryDuration(double seconds) {
        long total = Math.max(0, Math.round(seconds));
        long hours = total / 3600;
        long minutes = (total % 3600) / 60;
        long secs = total % 60;
        return hours > 0
                ? String.format(Locale.ROOT, "%d:%02d", hours, minutes)
                : String.format(Locale.ROOT, "%d:%02d", minutes, secs);
    }

    private void updateLibraryHealthViews(JSONObject job) {
        if (libHealthStatusView == null || libHealthSummaryView == null) return;
        if (job == null) {
            libHealthStatusView.setText("No response from the piano.");
            libHealthSummaryView.setText("");
            return;
        }
        String status = job.optString("status", "");
        if ("running".equals(status)) {
            libHealthStatusView.setText("Checking library…");
            return;
        }
        if (!"done".equals(status)) {
            if (job.has("error") && !job.isNull("error")) {
                libHealthStatusView.setText("Library check failed: "
                        + job.optString("error"));
                libHealthSummaryView.setText("");
            } else {
                libHealthStatusView.setText("Library not checked yet.");
                libHealthSummaryView.setText("");
            }
            return;
        }
        libHealthStatusView.setText("Library check complete.");
        JSONObject report = job.optJSONObject("report");
        JSONObject src = report != null ? report : job;
        JSONArray duplicates = src.optJSONArray("duplicates");
        JSONArray corrupt = src.optJSONArray("corrupt");
        JSONArray missing = src.optJSONArray("missing");
        int dupCount = duplicates == null ? 0 : duplicates.length();
        int corruptCount = corrupt == null ? 0 : corrupt.length();
        int missingCount = missing == null ? 0 : missing.length();

        StringBuilder sb = new StringBuilder();
        sb.append("Tracks: ").append(src.optInt("total_tracks", 0))
                .append(" \u00b7 Total time: ")
                .append(formatLibraryDuration(src.optDouble("total_duration_s", 0)))
                .append(" \u00b7 Duplicates: ").append(dupCount)
                .append(" \u00b7 Corrupt: ").append(corruptCount)
                .append(" \u00b7 Missing: ").append(missingCount)
                .append('\n');

        if (duplicates != null) {
            int shown = Math.min(5, duplicates.length());
            for (int i = 0; i < shown; i++) {
                JSONObject dup = duplicates.optJSONObject(i);
                if (dup == null) continue;
                sb.append('\n').append("Duplicate (").append(dup.optLong("size", 0))
                        .append(" bytes, ")
                        .append(formatLibraryDuration(
                                dup.optDouble("duration_s", 0)))
                        .append("):");
                JSONArray paths = dup.optJSONArray("paths");
                if (paths != null) {
                    int pathShown = Math.min(3, paths.length());
                    for (int p = 0; p < pathShown; p++) {
                        sb.append('\n').append("  ").append(paths.optString(p, ""));
                    }
                }
            }
            if (duplicates.length() > shown) {
                sb.append('\n').append("\u2026 and ")
                        .append(duplicates.length() - shown)
                        .append(" more duplicate groups");
            }
        }
        if (corrupt != null && corrupt.length() > 0) {
            int shown = Math.min(5, corrupt.length());
            for (int i = 0; i < shown; i++) {
                sb.append('\n').append("Corrupt: ").append(corrupt.optString(i, ""));
            }
            if (corrupt.length() > shown) {
                sb.append('\n').append("\u2026 and ")
                        .append(corrupt.length() - shown)
                        .append(" more corrupt files");
            }
        }
        if (missing != null && missing.length() > 0) {
            int shown = Math.min(5, missing.length());
            for (int i = 0; i < shown; i++) {
                sb.append('\n').append("Missing: ").append(missing.optString(i, ""));
            }
            if (missing.length() > shown) {
                sb.append('\n').append("\u2026 and ")
                        .append(missing.length() - shown)
                        .append(" more missing files");
            }
        }
        if (job.has("error") && !job.isNull("error")) {
            sb.append('\n').append("Error: ").append(job.optString("error"));
        }
        libHealthSummaryView.setText(sb.toString());
    }

    private void scheduleLibraryHealthPoll() {
        if (libHealthPolling) return;
        libHealthPolling = true;
        if (libHealthPoller == null) {
            libHealthPoller = () -> {
                if (libHealthDialog == null || !libHealthDialog.isShowing()) {
                    libHealthPolling = false;
                    return;
                }
                if (!connected) {
                    libHealthPolling = false;
                    return;
                }
                bg.execute(() -> {
                    JSONObject job = sendRequest(req("cmd", "library_health"));
                    ui.post(() -> {
                        updateLibraryHealthViews(job);
                        if (job != null
                                && "running".equals(job.optString("status", ""))) {
                            ui.postDelayed(libHealthPoller, 2000);
                        } else {
                            libHealthPolling = false;
                        }
                    });
                });
            };
        }
        ui.postDelayed(libHealthPoller, 2000);
    }

    private void startLibraryHealthCheck() {
        if (!connected) return;
        if (libHealthDialog != null && libHealthDialog.isShowing()) return;

        LinearLayout box = column();
        box.setBackground(rounded(0xFF1A1D26, 20));
        box.setPadding(dpi(22), dpi(20), dpi(22), dpi(14));
        box.addView(text("Library health", 17, TEXT, true));
        libHealthStatusView = text("Starting…", 13, ACCENT, true);
        add(box, libHealthStatusView, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 8, 0, 0);
        libHealthSummaryView = text("", 12, TEXT, false);
        libHealthSummaryView.setLineSpacing(dpi(3), 1f);
        libHealthSummaryView.setTextIsSelectable(true);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(libHealthSummaryView, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        LinearLayout.LayoutParams scrollLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dpi(280));
        scrollLp.setMargins(0, dpi(8), 0, 0);
        box.addView(scroll, scrollLp);

        LinearLayout buttons = row();
        buttons.setGravity(Gravity.END);
        add(box, buttons, ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, 0, 12, 0, 0);
        libHealthDialog = showBoxDialog(box);
        final AlertDialog dialog = libHealthDialog;
        dialog.setOnDismissListener(d -> {
            libHealthPolling = false;
            if (libHealthPoller != null) ui.removeCallbacks(libHealthPoller);
            if (libHealthDialog == dialog) {
                libHealthDialog = null;
                libHealthStatusView = null;
                libHealthSummaryView = null;
            }
        });
        TextView close = pillButton("CLOSE", true);
        close.setOnClickListener(v -> dialog.dismiss());
        buttons.addView(close);

        bg.execute(() -> {
            JSONObject job = null;
            try {
                job = sendRequest(new JSONObject()
                        .put("cmd", "library_health").put("action", "start"));
            } catch (JSONException ignored) {
                // literal keys
            }
            final JSONObject started = job;
            ui.post(() -> {
                updateLibraryHealthViews(started);
                if (started != null
                        && "running".equals(started.optString("status", ""))) {
                    scheduleLibraryHealthPoll();
                }
            });
        });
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
        final String source;
        final String path;

        Track(int id, String name, String folder) {
            this(id, name, folder, "", "");
        }

        Track(int id, String name, String folder, String source, String path) {
            this.id = id;
            this.name = name;
            this.folder = folder;
            this.source = source == null ? "" : source;
            this.path = path == null ? "" : path;
        }
    }

    /** Queue/history snapshot entry ({id, name}). */
    private static final class IdName {
        final int id;
        final String name;

        IdName(int id, String name) {
            this.id = id;
            this.name = name == null ? "" : name;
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
        static final int STOP = 7;
        static final int REPEAT = 8;
        static final int REPEAT_ONE = 9;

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
                case STOP: {
                    float side = size * 0.26f;
                    float radius = size * 0.10f;
                    RectF square = new RectF(cx - side, cy - side,
                            cx + side, cy + side);
                    paint.setStyle(Paint.Style.FILL);
                    canvas.drawRoundRect(square, radius, radius, paint);
                    paint.setStyle(Paint.Style.FILL_AND_STROKE);
                    break;
                }
                case REPEAT:
                case REPEAT_ONE: {
                    float radius = size * 0.30f;
                    float stroke = size * 0.09f;
                    paint.setStyle(Paint.Style.STROKE);
                    paint.setStrokeWidth(stroke);
                    RectF arc = new RectF(cx - radius, cy - radius,
                            cx + radius, cy + radius);
                    canvas.drawArc(arc, 35f, 130f, false, paint);
                    canvas.drawArc(arc, 215f, 130f, false, paint);
                    paint.setStyle(Paint.Style.FILL);
                    float arrow = size * 0.12f;
                    // arrowhead at the end of the top arc (165 degrees)
                    double a1 = Math.toRadians(165);
                    float x1 = (float) (cx + radius * Math.cos(a1));
                    float y1 = (float) (cy + radius * Math.sin(a1));
                    double a1t = Math.toRadians(165 - 90);
                    float tx1 = (float) Math.cos(a1t);
                    float ty1 = (float) Math.sin(a1t);
                    path.reset();
                    path.moveTo(x1 + tx1 * arrow, y1 + ty1 * arrow);
                    path.lineTo((float) (x1 - ty1 * arrow * 0.9),
                            (float) (y1 + tx1 * arrow * 0.9));
                    path.lineTo((float) (x1 - tx1 * arrow * 0.4),
                            (float) (y1 - ty1 * arrow * 0.4));
                    path.close();
                    canvas.drawPath(path, paint);
                    // arrowhead at the end of the bottom arc (345 degrees)
                    double a2 = Math.toRadians(345);
                    float x2 = (float) (cx + radius * Math.cos(a2));
                    float y2 = (float) (cy + radius * Math.sin(a2));
                    double a2t = Math.toRadians(345 - 90);
                    float tx2 = (float) Math.cos(a2t);
                    float ty2 = (float) Math.sin(a2t);
                    path.reset();
                    path.moveTo(x2 + tx2 * arrow, y2 + ty2 * arrow);
                    path.lineTo((float) (x2 - ty2 * arrow * 0.9),
                            (float) (y2 + tx2 * arrow * 0.9));
                    path.lineTo((float) (x2 - tx2 * arrow * 0.4),
                            (float) (y2 - ty2 * arrow * 0.4));
                    path.close();
                    canvas.drawPath(path, paint);
                    if (kind == REPEAT_ONE) {
                        paint.setTextSize(size * 0.42f);
                        paint.setTextAlign(Paint.Align.CENTER);
                        canvas.drawText("1", cx, cy + size * 0.15f, paint);
                        paint.setTextAlign(Paint.Align.LEFT);
                    }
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
        private OnSeek onPreview;

        ProgressView(Context context) { super(context); }

        void setOnSeekFraction(OnSeek cb) { this.onSeek = cb; setClickable(true); }
        void setOnPreviewFraction(OnSeek cb) { this.onPreview = cb; setClickable(true); }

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
                    seekTo(e.getX());
                    if (onPreview != null) onPreview.onSeek(fraction);
                    return true;
                case android.view.MotionEvent.ACTION_MOVE:
                    seekTo(e.getX());
                    if (onPreview != null) onPreview.onSeek(fraction);
                    return true;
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
