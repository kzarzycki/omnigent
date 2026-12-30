package ai.omnigent.android

import com.google.firebase.messaging.FirebaseMessagingService

/**
 * Hears about new push tokens. The system draws the notices itself, so the app isn't woken
 * for them. A notice that arrives while the app is on screen reaches [onMessageReceived],
 * which ignores it: the page tells the user.
 */
class PushMessagingService : FirebaseMessagingService() {
    override fun onNewToken(token: String) {
        onTokenChanged?.invoke()
    }

    companion object {
        /** Called on a background thread. */
        @Volatile
        var onTokenChanged: (() -> Unit)? = null
    }
}
