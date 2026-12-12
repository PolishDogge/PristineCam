package com.pristinecam

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class TsMuxerTest {

    @Test
    fun patAndPmtPacketsAre188BytesWithSyncAndIncrementingCc() {
        val muxer = TsMuxer()
        val pat1 = muxer.createPat()
        val pat2 = muxer.createPat()
        val pmt1 = muxer.createPmt()

        assertEquals(188, pat1.size)
        assertEquals(188, pmt1.size)
        assertEquals(0x47.toByte(), pat1[0])
        assertEquals(0x47.toByte(), pmt1[0])

        // PAT PID = 0x0000, PUSI = 1 -> byte[1] = 0x40, byte[2] = 0x00
        assertEquals(0x40.toByte(), pat1[1])
        assertEquals(0x00.toByte(), pat1[2])

        // Continuity counter increments from 0 to 1
        assertEquals(0, pat1[3].toInt() and 0x0F)
        assertEquals(1, pat2[3].toInt() and 0x0F)
    }

    @Test
    fun muxNalProducesAlignedTsPacketsWithAdaptationPadding() {
        val muxer = TsMuxer()
        val nal = byteArrayOf(0x00, 0x00, 0x00, 0x01, 0x65, 0x88.toByte(), 0x84.toByte())
        val ts = muxer.muxNal(nal, ptsUs = 1_000_000L, isKeyFrame = true)

        // Keyframe emits PAT + PMT + 1 PES packet = 3 * 188 bytes
        assertEquals(3 * 188, ts.size)
        for (i in 0 until 3) {
            assertEquals(0x47.toByte(), ts[i * 188])
        }

        // Video PES packet has adaptation + payload (0x30) and video PID 0x0100
        val videoStart = 2 * 188
        assertEquals(0x41.toByte(), ts[videoStart + 1])
        assertEquals(0x00.toByte(), ts[videoStart + 2])
        assertTrue((ts[videoStart + 3].toInt() and 0x30) == 0x30)
    }
}
