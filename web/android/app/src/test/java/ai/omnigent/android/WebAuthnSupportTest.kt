package ai.omnigent.android

import android.webkit.WebView
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertFalse
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class WebAuthnSupportTest {
    @Test
    fun enableDoesNotThrowAndReportsUnsupportedWithoutRealWebView() {
        val webView = WebView(ApplicationProvider.getApplicationContext())
        // Robolectric has no WebView provider, so the feature is unsupported:
        // the helper must degrade to false instead of crashing the shell.
        assertFalse(WebAuthnSupport.enable(webView.settings))
    }
}
