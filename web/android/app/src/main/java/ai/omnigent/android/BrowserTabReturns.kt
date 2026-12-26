package ai.omnigent.android

import java.net.URI

/**
 * The app link a page of the server sends its answer to, when the shell opened that page in a
 * browser tab for the web view (creating a passkey, or confirming with one).
 */
internal object BrowserTabRedirect {
    const val SCHEME = "omnigent"
    private const val AUTHORITY = "auth"
    private const val PATH = "/passkey"

    /** Whether [callback] is addressed to this redirect: the scheme, the authority, the path. */
    fun matches(callback: URI): Boolean =
        callback.scheme.equals(SCHEME, ignoreCase = true) &&
            callback.rawAuthority.equals(AUTHORITY, ignoreCase = true) &&
            callback.rawPath == PATH
}

/**
 * The one browser tab the page is waiting for. Auth Tab returns the link to [MainActivity]; a
 * Custom Tab's reaches [DeepLinkActivity], in the same process, so both answer it here.
 *
 * Any app can send the app a link, so only one carrying the `state` of the open tab counts. The
 * wait ends with the process, as the page that asked does. Every method runs on the main thread.
 */
internal object BrowserTabReturns {
    private class Waiting(
        val state: String,
        val answer: (String?) -> Unit,
    )

    private var waiting: Waiting? = null

    /** Waits for the tab carrying [state]; [answer] gets its link, or null when it closed. */
    fun begin(
        state: String,
        answer: (String?) -> Unit,
    ) {
        cancel()
        waiting = Waiting(state, answer)
    }

    /** Answers the page with [callback]; false when it isn't the open tab's. */
    fun complete(callback: URI): Boolean {
        val current = waiting ?: return false
        if (!BrowserTabRedirect.matches(callback)) return false
        if (statesOf(callback) != listOf(current.state)) return false
        waiting = null
        current.answer(callback.toString())
        return true
    }

    /** The tab closed without an answer; does nothing once a link answered it. */
    fun cancel() {
        val current = waiting ?: return
        waiting = null
        current.answer(null)
    }

    /** Drops the wait without an answer: the page that asked is gone. */
    fun forget() {
        waiting = null
    }

    private fun statesOf(callback: URI): List<String> =
        callback.rawQuery
            .orEmpty()
            .split("&")
            .filter { it.startsWith("state=") }
            .map { it.removePrefix("state=") }
}
