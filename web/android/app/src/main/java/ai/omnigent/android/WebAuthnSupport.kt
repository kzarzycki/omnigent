package ai.omnigent.android

import android.webkit.WebSettings
import androidx.webkit.WebSettingsCompat
import androidx.webkit.WebViewFeature

/**
 * Lets the in-app WebView run WebAuthn / passkey ceremonies through Android's
 * Credential Manager (Google Password Manager, 1Password, ...). Without this the
 * page sees "Error connecting to Web Authentication service."
 *
 * Android only honours it when the server's `/.well-known/assetlinks.json`
 * lists this app's package and signing-cert SHA-256 (see the server's
 * OMNIGENT_ANDROID_ASSET_LINKS_SHA256). If the WebView is too old to support
 * the setting, or the server serves no statement, the ceremony fails here. So the
 * page runs passkey enrolment in a browser tab instead (see [BrowserTabReturns]),
 * where passkeys work on any origin.
 */
object WebAuthnSupport {
    /** Enable WebAuthn for the app on [settings]; returns whether the WebView supports it. */
    fun enable(settings: WebSettings): Boolean {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_AUTHENTICATION)) return false
        WebSettingsCompat.setWebAuthenticationSupport(
            settings,
            WebSettingsCompat.WEB_AUTHENTICATION_SUPPORT_FOR_APP,
        )
        return true
    }
}
