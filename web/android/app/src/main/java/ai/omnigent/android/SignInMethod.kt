package ai.omnigent.android

import java.net.URI

/** The app's RFC 8252 §7.1 redirect for native OIDC sign-in. */
internal object OidcRedirect {
    const val SCHEME = "ai.omnigent.android"
    const val REDIRECT_URI = "ai.omnigent.android:/oauth/callback"
    private const val PATH = "/oauth/callback"

    /** Whether [callback] is addressed to this redirect: the scheme, no authority, the path. */
    fun matches(callback: URI): Boolean =
        callback.scheme.equals(SCHEME, ignoreCase = true) &&
            callback.rawAuthority == null &&
            callback.rawPath == PATH
}

/**
 * The app link an accounts server's login page sends its one-time code to. Any app can claim
 * `omnigent://`, so the code is bound to a PKCE challenge and the link carries a random `state`.
 */
internal object AccountsRedirect {
    const val SCHEME = "omnigent"
    const val REDIRECT_URI = "omnigent://auth/callback"
    private const val AUTHORITY = "auth"
    private const val PATH = "/callback"

    /** Whether [callback] is addressed to this redirect: the scheme, the authority, the path. */
    fun matches(callback: URI): Boolean =
        callback.scheme.equals(SCHEME, ignoreCase = true) &&
            callback.rawAuthority.equals(AUTHORITY, ignoreCase = true) &&
            callback.rawPath == PATH
}

/** How the shell signs in to a server in a browser tab, outside its web view. */
internal enum class SignInMethod(
    /** Names the method in a stored attempt. */
    val wireName: String,
    val redirectScheme: String,
) {
    /** The server's identity provider, with a refresh grant that renews the session. */
    OIDC("oidc", OidcRedirect.SCHEME) {
        override fun ownsCallback(callback: URI) = OidcRedirect.matches(callback)
    },

    /** An accounts server's own login page, where a passkey works on any origin. */
    ACCOUNTS("accounts", AccountsRedirect.SCHEME) {
        override fun ownsCallback(callback: URI) = AccountsRedirect.matches(callback)
    }, ;

    /** Whether [callback] is addressed to this method's redirect. */
    abstract fun ownsCallback(callback: URI): Boolean

    companion object {
        /** The method whose redirect [callback] is addressed to, if any. */
        fun ofCallback(callback: URI): SignInMethod? =
            entries.firstOrNull { it.ownsCallback(callback) }
    }
}
