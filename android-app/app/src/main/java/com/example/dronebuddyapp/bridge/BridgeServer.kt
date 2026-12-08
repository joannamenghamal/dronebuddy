package com.example.dronebuddyapp.bridge

import android.util.Log
import org.java_websocket.WebSocket
import org.java_websocket.WebSocketImpl
import org.java_websocket.exceptions.WebsocketNotConnectedException
import org.java_websocket.handshake.ClientHandshake
import org.java_websocket.server.WebSocketServer
import org.json.JSONObject
import java.net.InetSocketAddress
import java.nio.channels.SocketChannel
import java.util.Timer
import java.util.TimerTask
import kotlin.concurrent.thread

/**
 * Server-side half of DRONE_BRIDGE.md's protocol. The Python autonomy
 * process is the client; this app is the server, since the aircraft-side
 * connection (this phone/RC) is the one with a stable, known address on the
 * local network while the Python process may be run from any machine that
 * can reach it.
 *
 * This class only carries messages. It never touches the DJI SDK: the app
 * (DroneManagerViewModel and the dronecontrollers/ classes) owns the aircraft connection and
 * decides what every command means for the aircraft. Inbound messages are
 * decoded and handed to [Handler]; outbound telemetry/video/acks are sent on
 * the app's behalf.
 *
 * The one thing it does on its own is notice link silence: if no message
 * (including heartbeats) arrives within connectionLossTimeoutMs, it tells
 * the handler via [Handler.onLinkLost] - onMessage alone would never fire
 * again to notice a client that simply stopped sending. Every inbound
 * flight_command is validated by ProtocolCodec before it is handed on, so
 * malformed input never reaches the app.
 *
 * Audio (`say` and `tone` in, `voice_command` out) is passed through to the app and never
 * touches flight: a failing speech callback is logged and nothing else changes.
 */
class BridgeServer(
    port: Int,
    private val handler: Handler,
    private val connectionLossTimeoutMs: Long = 3000L,
    private val onSay: (BridgeMessage.Say) -> Unit = {},
    private val onTone: (BridgeMessage.Tone) -> Unit = {},
    /** The server is bound to its port and accepting the laptop's connection. */
    private val onListening: () -> Unit = {},
    /** The server itself failed, e.g. it couldn't bind its port, so nothing can connect. */
    private val onServerError: (Exception) -> Unit = {},
) : WebSocketServer(InetSocketAddress(port)) {

    /**
     * Implemented by the app side that owns the aircraft. Called on the
     * WebSocket server's threads; implementations must not block.
     */
    interface Handler {
        fun onClientConnected()

        /** Socket closed or errored. */
        fun onClientDisconnected()

        /** Socket still open but silent for connectionLossTimeoutMs. Fires once per silence. */
        fun onLinkLost()

        /** Already validated by ProtocolCodec. */
        fun onFlightCommand(command: BridgeMessage.FlightCommand)

        fun onEmergencyStop()

        /** Call [reply] once the action has succeeded or failed; it sends the ack. */
        fun onTakeoff(reply: (ok: Boolean, detail: String?) -> Unit)

        fun onLand(reply: (ok: Boolean, detail: String?) -> Unit)
    }

    companion object {
        private const val TAG = "BridgeServer"
        // About two 640-px JPEG frames
        private const val SEND_BUFFER_BYTES = 64 * 1024
    }

    @Volatile private var lastMessageAtMs: Long = 0L
    @Volatile private var linkLostReported = false
    @Volatile private var activeClient: WebSocket? = null
    private val watchdogTimer = Timer("bridge-watchdog", true)

    override fun onOpen(conn: WebSocket, handshake: ClientHandshake) {
        Log.i(TAG, "client connected: ${conn.remoteSocketAddress}")
        // A small OS send buffer, so a slow link shows up in hasBufferedData() (and
        // sendVideoFrame drops frames) straight away, instead of the OS quietly
        // queueing megabytes of video that would reach the laptop seconds late.
        try {
            ((conn as? WebSocketImpl)?.channel as? SocketChannel)?.socket()?.sendBufferSize = SEND_BUFFER_BYTES
        } catch (e: Exception) {
            Log.w(TAG, "couldn't shrink the send buffer: ${e.message}")
        }
        activeClient = conn
        lastMessageAtMs = System.currentTimeMillis()
        linkLostReported = false
        handler.onClientConnected()
    }

    override fun onClose(conn: WebSocket, code: Int, reason: String, remote: Boolean) {
        Log.w(TAG, "client disconnected: code=$code reason=$reason")
        if (activeClient === conn) {
            activeClient = null
            handler.onClientDisconnected()
        }
    }

    override fun onMessage(conn: WebSocket, message: String) {
        lastMessageAtMs = System.currentTimeMillis()
        linkLostReported = false
        val json = try {
            JSONObject(message)
        } catch (e: Exception) {
            Log.w(TAG, "malformed JSON, ignoring: ${e.message}")
            return
        }

        when (ProtocolCodec.messageType(json)) {
            "flight_command" -> handleFlightCommand(conn, json)
            "heartbeat" -> sendQuietly(conn, ProtocolCodec.encodeAck(BridgeMessage.Ack("heartbeat", true)))
            "emergency_stop" -> {
                Log.w(TAG, "emergency_stop received from client")
                handler.onEmergencyStop()
                sendQuietly(conn, ProtocolCodec.encodeAck(BridgeMessage.Ack("emergency_stop", true)))
            }
            "takeoff" -> handler.onTakeoff { ok, detail ->
                sendQuietly(conn, ProtocolCodec.encodeAck(BridgeMessage.Ack("takeoff", ok, detail)))
            }
            "land" -> handler.onLand { ok, detail ->
                sendQuietly(conn, ProtocolCodec.encodeAck(BridgeMessage.Ack("land", ok, detail)))
            }
            "say" -> handleSay(json)
            "tone" -> handleTone(json)
            else -> Log.w(TAG, "unknown message type, ignoring")
        }
    }

    private fun handleFlightCommand(conn: WebSocket, json: JSONObject) {
        val cmd = ProtocolCodec.decodeFlightCommand(json)
        if (cmd == null) {
            sendQuietly(
                conn,
                ProtocolCodec.encodeAck(
                    BridgeMessage.Ack("flight_command", false, "validation failed")
                ),
            )
            return
        }
        handler.onFlightCommand(cmd)
        sendQuietly(conn, ProtocolCodec.encodeAck(BridgeMessage.Ack("flight_command", true)))
    }

    /** No ack: a missed sentence is simply replaced by the next alert. */
    private fun handleSay(json: JSONObject) {
        val say = ProtocolCodec.decodeSay(json)
        if (say == null) {
            Log.w(TAG, "malformed say, ignoring")
            return
        }
        try {
            onSay(say)
        } catch (e: Exception) {
            Log.e(TAG, "speaking failed", e)
        }
    }

    /** No ack either: a missed tone is replaced by the next one 2 s later. */
    private fun handleTone(json: JSONObject) {
        val tone = ProtocolCodec.decodeTone(json)
        if (tone == null) {
            Log.w(TAG, "malformed tone, ignoring")
            return
        }
        try {
            onTone(tone)
        } catch (e: Exception) {
            Log.e(TAG, "playing a tone failed", e)
        }
    }

    /** For the push-to-talk screen. False if there's no Python client or the command is unknown. */
    fun sendVoiceCommand(command: BridgeMessage.VoiceCommand): Boolean {
        val encoded = ProtocolCodec.encodeVoiceCommand(command) ?: return false
        val client = activeClient ?: return false
        return try {
            client.send(encoded)
            true
        } catch (e: WebsocketNotConnectedException) {
            false
        }
    }

    override fun onError(conn: WebSocket?, ex: Exception) {
        Log.e(TAG, "socket error", ex)
        if (conn == null) {
            // java-websocket reports server-level failures (like the port being in
            // use) with no connection
            onServerError(ex)
        } else if (conn === activeClient) {
            handler.onClientDisconnected()
        }
    }

    override fun onStart() {
        Log.i(TAG, "listening on port $port")
        startWatchdog()
        onListening()
    }

    private fun startWatchdog() {
        val checkIntervalMs = 200L
        watchdogTimer.scheduleAtFixedRate(
            object : TimerTask() {
                override fun run() {
                    activeClient ?: return
                    val silentForMs = System.currentTimeMillis() - lastMessageAtMs
                    if (silentForMs >= connectionLossTimeoutMs && !linkLostReported) {
                        Log.w(TAG, "connection loss: no message for ${silentForMs}ms")
                        linkLostReported = true
                        handler.onLinkLost()
                    }
                }
            },
            checkIntervalMs,
            checkIntervalMs,
        )
    }

    /**
     * The client can disconnect between any check and the send - e.g. a
     * takeoff/land reply arriving from a DJI callback after Python went
     * away - and java-websocket throws in that case. Dropping the message
     * is right: there's no one left to receive it.
     */
    private fun sendQuietly(conn: WebSocket?, message: String) {
        try {
            conn?.send(message)
        } catch (e: WebsocketNotConnectedException) {
            Log.d(TAG, "client gone, dropping outbound message")
        }
    }

    fun sendTelemetry(telemetry: BridgeMessage.Telemetry) {
        sendQuietly(activeClient, ProtocolCodec.encodeTelemetry(telemetry))
    }

    /**
     * Video frames go out as raw binary WS frames (JPEG bytes, no JSON
     * envelope) rather than through ProtocolCodec — DRONE_BRIDGE.md leaves
     * them a separate channel on the same socket from the JSON control/
     * telemetry traffic, since base64-wrapping a binary blob into JSON would
     * cost ~33% more bandwidth for no benefit on a link this latency-sensitive.
     */
    fun sendVideoFrame(jpegBytes: ByteArray) {
        val client = activeClient ?: return
        // If the last frame (or anything else) is still waiting to go out, the link
        // isn't keeping up: drop this frame rather than queue it. Queued frames only
        // arrive later and later, and the queue grows without limit.
        if (client.hasBufferedData()) {
            droppedVideoFrames++
            if (droppedVideoFrames % 50 == 0L) {
                Log.w(TAG, "link too slow for video: $droppedVideoFrames frames dropped so far")
            }
            return
        }
        try {
            client.send(jpegBytes)
        } catch (e: WebsocketNotConnectedException) {
            Log.d(TAG, "client gone, dropping video frame")
        }
    }

    @Volatile var droppedVideoFrames = 0L
        private set

    fun shutdownServer() {
        watchdogTimer.cancel()
        thread { stop() }
    }
}
