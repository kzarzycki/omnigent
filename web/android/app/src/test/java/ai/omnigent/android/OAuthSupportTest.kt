package ai.omnigent.android

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class OAuthSupportTest {
    /** The shapes the server checks a `code_verifier` and an S256 `code_challenge` against. */
    @Test
    fun `every verifier is new and, like its challenge, has the RFC's shape`() {
        val verifiers = List(200) { OAuthSupport.randomValue() }

        assertEquals(verifiers.size, verifiers.toSet().size)
        verifiers.forEach { verifier ->
            assertTrue(verifier, Regex("[A-Za-z0-9._~-]{43,128}").matches(verifier))
            val challenge = OAuthSupport.challenge(verifier)
            assertTrue(challenge, Regex("[A-Za-z0-9_-]{43}").matches(challenge))
        }
    }
}
