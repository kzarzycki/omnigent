package ai.omnigent.android

import android.content.ActivityNotFoundException
import android.content.Intent
import androidx.activity.result.ActivityResultLauncher
import androidx.activity.result.contract.ActivityResultContract
import androidx.browser.auth.AuthTabIntent
import androidx.core.app.ActivityOptionsCompat
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import java.net.URI
import java.util.UUID

@RunWith(RobolectricTestRunner::class)
class OidcSignInLauncherTest {
    private val context = ApplicationProvider.getApplicationContext<android.content.Context>()
    private val credentials =
        OidcCredentials(
            store =
                object : OidcCredentialStorage {
                    override fun load(origin: String): OidcRefreshGrant? = null

                    override fun save(
                        origin: String,
                        grant: OidcRefreshGrant,
                    ) = Unit

                    override fun delete(origin: String) = Unit
                },
            pending =
                OidcPendingSignInStore(
                    context,
                    EncryptedRecordStore(context, "test-oidc-${UUID.randomUUID()}", PlainCipher),
                ),
            transport = { throw AssertionError("no network expected") },
        )
    private val handoff = OAuthCallbackHandoff(context)

    @Test
    fun `the sign-in opens in a browser for the app's redirect scheme`() {
        handoff.markInProgress()
        val launcher = RecordingLauncher()

        assertTrue(
            OidcSignInLauncher(
                credentials,
                handoff,
            ).start(launcher, OidcConnection("https://omni.example", "ap_session")),
        )

        val intent = launcher.launched.single()
        assertEquals("https", intent.data?.scheme)
        assertEquals("/auth/login", intent.data?.path)
        assertEquals(
            "ai.omnigent.android",
            intent.data?.getQueryParameter("native_redirect_uri")?.substringBefore(':'),
        )
        assertFalse(handoff.isInProgress())
    }

    @Test
    fun `an accounts sign-in opens the login page for the app's link scheme`() {
        val launcher = RecordingLauncher()

        assertTrue(
            OidcSignInLauncher(credentials, handoff).start(
                launcher,
                OidcConnection("https://omni.example:8443", "ap_session", SignInMethod.ACCOUNTS),
            ),
        )

        val intent = launcher.launched.single()
        assertEquals("https://omni.example:8443/login", intent.dataString?.substringBefore('?'))
        assertEquals("1", intent.data?.getQueryParameter("mobile_handoff"))
        assertEquals("S256", intent.data?.getQueryParameter("code_challenge_method"))
        assertEquals(43, intent.data?.getQueryParameter("code_challenge")?.length)
        // Auth Tab hands only this scheme back to the app.
        assertEquals("omnigent", intent.getStringExtra(AuthTabIntent.EXTRA_REDIRECT_SCHEME))
    }

    @Test
    fun `a browser that can't open discards the attempt`() {
        val launcher = RecordingLauncher(fail = true)

        assertFalse(
            OidcSignInLauncher(
                credentials,
                handoff,
            ).start(launcher, OidcConnection("https://omni.example", "ap_session")),
        )

        assertThrows(OidcSignInException.InvalidCallback::class.java) {
            credentials.completeSignIn(URI("ai.omnigent.android:/oauth/callback?state=s&code=c"))
        }
    }

    private class RecordingLauncher(
        private val fail: Boolean = false,
    ) : ActivityResultLauncher<Intent>() {
        val launched = mutableListOf<Intent>()

        override val contract: ActivityResultContract<Intent, *>
            get() = throw UnsupportedOperationException()

        override fun launch(
            input: Intent,
            options: ActivityOptionsCompat?,
        ) {
            if (fail) throw ActivityNotFoundException("no browser")
            launched += input
        }

        override fun unregister() = Unit
    }

    private object PlainCipher : RecordCipher {
        override fun encrypt(
            plaintext: ByteArray,
            associatedData: ByteArray,
        ): ByteArray = plaintext

        override fun decrypt(
            ciphertext: ByteArray,
            associatedData: ByteArray,
        ): ByteArray = ciphertext
    }
}
