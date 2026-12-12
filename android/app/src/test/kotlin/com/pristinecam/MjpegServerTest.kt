package com.pristinecam

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.HttpURLConnection
import java.net.URL

class MjpegServerTest {

    @Test
    fun statusEndpointAndClientTrackingWork() {
        val server = MjpegServer(0)
        server.statusProvider = {
            MjpegServer.StreamStatus(
                battery = 87,
                charging = true,
                fps = 60,
                width = 1280,
                height = 720,
                codec = "h264"
            )
        }
        server.start()
        try {
            assertFalse(server.hasH264Clients())
            assertFalse(server.hasMjpegClients())

            val port = server.listeningPort
            val conn = URL("http://127.0.0.1:$port/status").openConnection() as HttpURLConnection
            assertEquals(200, conn.responseCode)
            val body = conn.inputStream.bufferedReader().readText()
            assertTrue(body.contains("\"battery\":87"))
            assertTrue(body.contains("\"charging\":true"))
            assertTrue(body.contains("\"fps\":60"))
            conn.disconnect()
        } finally {
            server.stop()
        }
    }
}
