package ai.omnigent.android

import android.app.Application
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.webkit.WebView
import androidx.core.app.NotificationCompat
import androidx.test.core.app.ApplicationProvider
import com.google.firebase.FirebaseApp
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.util.concurrent.Executor

/** Push notices: the token given to the page, its end, and a tapped notice. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class PushMessagesTest {
    /** Google's side: makes numbered tokens, and can be out of reach. */
    private class FakeTokens : PushTokens {
        var reachable = true
        var deletions = 0
        private var made = 1

        override fun current(onToken: (String?) -> Unit) {
            onToken(if (reachable) "token-$made" else null)
        }

        override fun delete(onDone: (Boolean) -> Unit) {
            if (reachable) {
                deletions++
                made++
            }
            onDone(reachable)
        }
    }

    private lateinit var context: Application
    private val google = FakeTokens()

    @Before
    fun setUp() {
        context = ApplicationProvider.getApplicationContext()
        MainActivity.manifestReader = { ServerManifest.BASELINE }
        MainActivity.oidcWorker = Executor { it.run() }
        MainActivity.pushTokens = { google }
        ServerStore(context).connect(SECOND)
        ServerStore(context).connect(FIRST)
    }

    @After
    fun tearDown() {
        MainActivity.manifestReader = { ServerManifest.fetch(it) }
        MainActivity.oidcWorker = null
        MainActivity.pushTokens = PhonePush::googleTokens
        PushMessagingService.onTokenChanged = null
    }

    @Test
    fun `the page's ask is answered with the token, by the ask's name`() {
        val activity = launch()

        activity.ask("getPushToken", "request" to "r1")

        assertEquals(tokenAnswer("r1", "\"token-1\""), activity.lastScript())
    }

    @Test
    fun `a new token is announced to the page`() {
        val activity = launch()

        PushMessagingService().onNewToken("token-2")

        assertEquals(
            "window.__omnigentNativeEmitPushTokenChanged && " +
                "window.__omnigentNativeEmitPushTokenChanged();",
            activity.lastScript(),
        )
    }

    @Test
    fun `switching server replaces the token`() {
        val activity = launch()
        activity.ask("switchServer", "url" to SECOND)
        assertEquals(1, google.deletions)

        activity.ask("getPushToken", "request" to "r1")

        assertEquals(tokenAnswer("r1", "\"token-2\""), activity.lastScript())
    }

    @Test
    fun `opening the same server again keeps the token`() {
        launch()
        launch()

        assertEquals(0, google.deletions)
    }

    @Test
    fun `signing out replaces the token`() {
        val activity = launch()

        activity.ask("deletePushToken")
        assertEquals(1, google.deletions)
        activity.ask("getPushToken", "request" to "r1")

        assertEquals(tokenAnswer("r1", "\"token-2\""), activity.lastScript())
    }

    @Test
    fun `a token that could not be deleted is never given to the next server`() {
        val activity = launch()
        google.reachable = false
        activity.ask("switchServer", "url" to SECOND)
        activity.ask("getPushToken", "request" to "r1")
        assertEquals(tokenAnswer("r1", "null"), activity.lastScript())

        google.reachable = true
        activity.ask("getPushToken", "request" to "r2")

        assertEquals(tokenAnswer("r2", "\"token-2\""), activity.lastScript())
        assertEquals(1, google.deletions)
    }

    @Test
    fun `tapping a push opens its session in the running app`() {
        val activity = launch()
        activity.webView().finishLoading()

        activity.receive(tap("abc123"))

        assertEquals(activation("/c/abc123"), activity.lastScript())
    }

    @Test
    fun `tapping a push starts a stopped app on its session`() {
        val activity =
            Robolectric.buildActivity(MainActivity::class.java, tap("abc123")).setup().get()

        assertEquals("/c/abc123", activity.declared<String?>("pendingNavigatePath"))
        activity.webView().finishLoading()
        assertNull(activity.declared<String?>("pendingNavigatePath"))
    }

    @Test
    fun `a push that doesn't name a session opens nothing`() {
        for (id in listOf(
            "",
            "../settings",
            "a/b",
            "https://evil.example",
            "a?b",
            "a".repeat(65),
        )) {
            assertNull(id, PhonePush.tappedPath(tap(id)))
        }
        assertNull(PhonePush.tappedPath(Intent()))
        assertNull(PhonePush.tappedPath(null))
    }

    @Test
    fun `opening the app clears Google's notices and keeps its own`() {
        val manager = context.getSystemService(NotificationManager::class.java)
        val own = NativeNotificationManager(context)
        own.setBadgeCount(1)
        val notice =
            NotificationCompat
                .Builder(context, "omnigent.sessions")
                .setSmallIcon(R.drawable.ic_notification)
                .build()
        manager.notify("abc123", 1, notice)
        assertEquals(2, manager.activeNotifications.size)

        launch()

        assertEquals(listOf(null), manager.activeNotifications.map { it.tag })
    }

    @Test
    fun `a build without the Google settings starts with push off`() {
        MainActivity.pushTokens = PhonePush::googleTokens
        assertTrue(FirebaseApp.getApps(context).isEmpty())

        val activity = launch()
        activity.ask("getPushToken", "request" to "r1")
        assertEquals(tokenAnswer("r1", "null"), activity.lastScript())
        activity.ask("deletePushToken")
        activity.ask("switchServer", "url" to SECOND)
        assertEquals(SECOND, shadowOf(activity.webView()).lastLoadedUrl)
    }

    @Test
    fun `the page can ask for the token, follow it and end it`() {
        val source = NativeBridgeScript.source
        for (name in listOf(
            "getPushToken()",
            "onPushTokenChanged(callback)",
            "deletePushToken()",
        )) {
            assertTrue(name, source.contains(name))
        }
    }

    private fun launch(): MainActivity =
        Robolectric.buildActivity(MainActivity::class.java).setup().get()

    private fun tap(sessionId: String) =
        Intent(context as Context, MainActivity::class.java).putExtra("session_id", sessionId)

    private fun tokenAnswer(
        request: String,
        token: String,
    ) = "window.__omnigentNativeEmitPushToken && " +
        "window.__omnigentNativeEmitPushToken(\"$request\", $token);"

    private fun activation(path: String) =
        "window.__omnigentNativeEmitNotificationActivated && " +
            "window.__omnigentNativeEmitNotificationActivated(\"$path\");"

    private fun WebView.finishLoading() = webViewClient.onPageFinished(this, "$FIRST/")

    private fun MainActivity.lastScript(): String? = shadowOf(webView()).lastEvaluatedJavascript

    private fun MainActivity.webView(): WebView = declared("webView")

    /** Sends one message over the bridge, as the page does. */
    private fun MainActivity.ask(
        method: String,
        vararg fields: Pair<String, String>,
    ) {
        val bridge =
            MainActivity::class
                .java
                .getDeclaredMethod("bridgeListener")
                .apply { isAccessible = true }
                .invoke(this) as OmnigentBridgeListener
        bridge.handle(JSONObject(mapOf("method" to method, *fields)).toString())
    }

    private fun MainActivity.receive(intent: Intent) {
        MainActivity::class
            .java
            .getDeclaredMethod("onNewIntent", Intent::class.java)
            .apply { isAccessible = true }
            .invoke(this, intent)
    }

    @Suppress("UNCHECKED_CAST")
    private fun <T> MainActivity.declared(name: String): T =
        MainActivity::class
            .java
            .getDeclaredField(name)
            .apply { isAccessible = true }
            .get(this) as T

    private companion object {
        const val FIRST = "https://example.com"
        const val SECOND = "https://second.example.test"
    }
}
