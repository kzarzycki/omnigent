package ai.omnigent.android

import android.content.Context
import org.json.JSONObject
import java.util.UUID

/** The one browser sign-in in progress; [OidcPendingSignInStore] keeps it on device. */
internal interface OidcPendingSignIns {
    fun begin(
        connection: OidcConnection,
        state: String,
        verifier: String,
    ): OidcPendingSignInStore.PendingSignIn

    fun load(): OidcPendingSignInStore.PendingSignIn?

    fun consume(expectedId: String): OidcPendingSignInStore.PendingSignIn?

    fun clear()
}

/**
 * The one browser sign-in in progress, encrypted so it survives Android killing the app
 * while the browser is in front. Consumed once by the callback that completes it.
 */
internal class OidcPendingSignInStore(
    context: Context,
    private val records: EncryptedRecordStore =
        EncryptedRecordStore(context, "oidc-sign-in-attempt"),
    private val now: () -> Long = System::currentTimeMillis,
) : OidcPendingSignIns {
    data class PendingSignIn(
        val id: String,
        val createdAtEpochMillis: Long,
        /** The server the sign-in is for, with the session cookie its manifest names. */
        val connection: OidcConnection,
        val state: String,
        val verifier: String,
    ) {
        override fun toString(): String = "PendingSignIn(id=$id, serverUrl=${connection.serverUrl})"
    }

    @Synchronized
    override fun begin(
        connection: OidcConnection,
        state: String,
        verifier: String,
    ): PendingSignIn {
        val pending =
            PendingSignIn(
                UUID.randomUUID().toString(),
                now(),
                connection,
                state,
                verifier,
            )
        records.write(RECORD_KEY, encode(pending))
        return pending
    }

    /** The attempt in progress; an expired one is discarded. */
    @Synchronized
    override fun load(): PendingSignIn? {
        val data = records.read(RECORD_KEY) ?: return null
        val pending = decode(data)
        val age = now() - pending.createdAtEpochMillis
        if (age !in 0..MAX_AGE_MS) {
            records.remove(RECORD_KEY)
            return null
        }
        return pending
    }

    /** Removes and returns the attempt, only if it is still [expectedId]. */
    @Synchronized
    override fun consume(expectedId: String): PendingSignIn? {
        val pending = load() ?: return null
        if (pending.id != expectedId) return null
        records.remove(RECORD_KEY)
        return pending
    }

    @Synchronized
    override fun clear() {
        records.remove(RECORD_KEY)
    }

    private fun encode(pending: PendingSignIn): ByteArray =
        JSONObject()
            .put("version", VERSION)
            .put("id", pending.id)
            .put("created_at_ms", pending.createdAtEpochMillis)
            .put("server_url", pending.connection.serverUrl)
            .put("cookie_name", pending.connection.cookieName)
            .put("method", pending.connection.method.wireName)
            .put("state", pending.state)
            .put("verifier", pending.verifier)
            .toString()
            .toByteArray()

    private fun decode(data: ByteArray): PendingSignIn {
        try {
            val record = JSONObject(data.toString(Charsets.UTF_8))
            if (record.getInt("version") != VERSION) throw CredentialStorageException.InvalidData()
            return PendingSignIn(
                id = record.getString("id"),
                createdAtEpochMillis = record.getLong("created_at_ms"),
                connection =
                    OidcConnection(
                        serverUrl = record.getString("server_url"),
                        cookieName = record.getString("cookie_name"),
                        method = method(record),
                    ),
                state = record.getString("state"),
                verifier = record.getString("verifier"),
            )
        } catch (error: CredentialStorageException) {
            throw error
        } catch (_: Exception) {
            throw CredentialStorageException.InvalidData()
        }
    }

    /** A record without a method is an OIDC sign-in begun before the app had another one. */
    private fun method(record: JSONObject): SignInMethod {
        if (!record.has("method")) return SignInMethod.OIDC
        val name = record.getString("method")
        return SignInMethod.entries.first { it.wireName == name }
    }

    private companion object {
        const val VERSION = 1
        const val RECORD_KEY = "pending"
        const val MAX_AGE_MS = 10 * 60 * 1_000L
    }
}
