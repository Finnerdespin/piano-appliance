package be.finn.piano;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/**
 * Receives the media notification's transport actions and forwards them to
 * the running {@link MainActivity} instance, if any. Kept deliberately tiny
 * and null-safe: the system instantiates this class when a notification
 * action fires, possibly while the activity is gone.
 */
public class MediaActionReceiver extends BroadcastReceiver {
    public static final String ACTION_PREV = "be.finn.piano.action.PREV";
    public static final String ACTION_PLAY_PAUSE =
            "be.finn.piano.action.PLAY_PAUSE";
    public static final String ACTION_NEXT = "be.finn.piano.action.NEXT";
    public static final String ACTION_STOP = "be.finn.piano.action.STOP";

    @Override
    public void onReceive(Context context, Intent intent) {
        try {
            MainActivity activity = MainActivity.instance;
            if (activity == null || intent == null) return;
            activity.handleMediaAction(intent.getAction());
        } catch (Exception ignored) {
            // media actions must never crash the app
        }
    }
}
