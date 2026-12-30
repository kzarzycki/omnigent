package ai.omnigent.android

import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging

/** Where this installation's push token comes from. Answers arrive on the main thread. */
interface PushTokens {
    /** The current token, made on first use; null when Google can't be reached. */
    fun current(onToken: (String?) -> Unit)

    /** Makes the token stop working. The next [current] makes a new one. */
    fun delete(onDone: (Boolean) -> Unit)
}

private object GooglePushTokens : PushTokens {
    override fun current(onToken: (String?) -> Unit) {
        FirebaseMessaging.getInstance().token.addOnCompleteListener { task ->
            onToken(if (task.isSuccessful) task.result else null)
        }
    }

    override fun delete(onDone: (Boolean) -> Unit) {
        FirebaseMessaging.getInstance().deleteToken().addOnCompleteListener { task ->
            onDone(task.isSuccessful)
        }
    }
}

/**
 * This installation's push token, tied to the server it was given to. Changing server or
 * signing out deletes it, so the server left behind can't notify this phone any more. That
 * needs the network, so an unfinished deletion is remembered and done before the next token.
 *
 * @param tokens Null in a build without the Google settings, where every ask answers null.
 */
class PhonePush(
    private val prefs: SharedPreferences,
    private val tokens: PushTokens?,
) {
    /** Names the server now open; a different one than before drops the token. */
    fun useServer(identity: String) {
        if (tokens == null) return
        val previous = prefs.getString(KEY_SERVER, null)
        if (previous == identity) return
        prefs.edit().putString(KEY_SERVER, identity).apply()
        if (previous != null) forget()
    }

    fun request(onToken: (String?) -> Unit) {
        if (tokens == null) {
            onToken(null)
            return
        }
        finishForgetting(tokens) { forgotten ->
            if (forgotten) tokens.current(onToken) else onToken(null)
        }
    }

    fun forget() {
        if (tokens == null) return
        prefs.edit().putBoolean(KEY_FORGETTING, true).apply()
        finishForgetting(tokens) {}
    }

    private fun finishForgetting(
        tokens: PushTokens,
        then: (Boolean) -> Unit,
    ) {
        if (!prefs.getBoolean(KEY_FORGETTING, false)) {
            then(true)
            return
        }
        tokens.delete { deleted ->
            if (deleted) prefs.edit().remove(KEY_FORGETTING).apply()
            then(deleted)
        }
    }

    companion object {
        /** Google's token, or null in a build without its settings, which never contacts it. */
        fun googleTokens(context: Context): PushTokens? =
            GooglePushTokens.takeIf { FirebaseApp.getApps(context).isNotEmpty() }

        fun preferences(context: Context): SharedPreferences =
            context.getSharedPreferences("ai.omnigent.android.push", Context.MODE_PRIVATE)

        /** The session a tapped push names, as an in-app path. The intent is untrusted. */
        fun tappedPath(intent: Intent?): String? =
            intent
                ?.getStringExtra(EXTRA_SESSION_ID)
                ?.takeIf { it.matches(SESSION_ID) }
                ?.let { "/c/$it" }

        /** The server's data field, which Google passes on as an extra of the tap. */
        const val EXTRA_SESSION_ID = "session_id"
        private val SESSION_ID = Regex("[A-Za-z0-9_-]{1,64}")
        private const val KEY_SERVER = "server"
        private const val KEY_FORGETTING = "forgetting"
    }
}
