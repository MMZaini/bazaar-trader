package dev.bazaarbot.bridge;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonElement;
import com.google.gson.JsonNull;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import net.minecraft.client.Minecraft;

import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicLong;
import java.util.function.Supplier;

/**
 * Loopback-only TCP server speaking newline-delimited JSON.
 *
 * <pre>
 * client -> {"id": 1, "op": "hello", "proto": 1}          (must be the first line, or the socket is closed)
 * client -> {"id": 2, "op": "state"}
 * server -> {"id": 2, "ok": true, "result": {...}}         (or {"id":2,"ok":false,"error":"..."})
 * server -> {"event": "chat", "t": 1733790000000, "data": {...}}   (pushed at any time)
 * </pre>
 *
 * Requests on one connection are handled in order. Every game interaction runs on the client thread.
 */
public final class BridgeServer {
	static final Gson GSON = new GsonBuilder().disableHtmlEscaping().create();
	private static final AtomicLong LAST_CLICK_AT = new AtomicLong();

	private final BridgeConfig config;
	private final Set<Conn> conns = ConcurrentHashMap.newKeySet();
	private volatile ServerSocket socket;
	private volatile boolean running;

	BridgeServer(BridgeConfig config) {
		this.config = config;
	}

	void start() {
		running = true;
		Thread t = new Thread(this::acceptLoop, "BazaarBridge-accept");
		t.setDaemon(true);
		t.start();
	}

	void stop() {
		running = false;
		try {
			ServerSocket s = socket;
			if (s != null) s.close();
		} catch (IOException ignored) {
		}
		for (Conn c : conns) c.close();
	}

	void broadcastEvent(String type, JsonObject data) {
		if (conns.isEmpty()) return;
		JsonObject ev = new JsonObject();
		ev.addProperty("event", type);
		ev.addProperty("t", System.currentTimeMillis());
		ev.add("data", data);
		String line = GSON.toJson(ev);
		for (Conn c : conns) {
			if (c.ready) c.send(line);
		}
	}

	private void acceptLoop() {
		try (ServerSocket ss = new ServerSocket()) {
			socket = ss;
			ss.setReuseAddress(true);
			ss.bind(new InetSocketAddress(InetAddress.getLoopbackAddress(), config.port), 8);
			BridgeLog.info("listening on 127.0.0.1:" + config.port);
			while (running) {
				Socket s = ss.accept();
				if (!s.getInetAddress().isLoopbackAddress()) {
					s.close();
					continue;
				}
				Conn c = new Conn(s);
				conns.add(c);
				c.start();
			}
		} catch (IOException e) {
			if (running) BridgeLog.error("bridge server stopped (is port " + config.port + " already in use?)", e);
		}
	}

	private final class Conn {
		private final Socket sock;
		private final LinkedBlockingQueue<String> out = new LinkedBlockingQueue<>(50_000);
		volatile boolean ready;
		private volatile boolean closed;

		Conn(Socket sock) {
			this.sock = sock;
		}

		void start() {
			Thread r = new Thread(this::readLoop, "BazaarBridge-read");
			r.setDaemon(true);
			r.start();
			Thread w = new Thread(this::writeLoop, "BazaarBridge-write");
			w.setDaemon(true);
			w.start();
		}

		void send(String line) {
			if (closed) return;
			if (!out.offer(line)) {
				BridgeLog.warn("controller is not reading; dropping connection");
				close();
			}
		}

		void close() {
			if (closed) return;
			closed = true;
			conns.remove(this);
			InputLock.releaseIfOwner(this);
			out.offer("");
			try {
				sock.close();
			} catch (IOException ignored) {
			}
		}

		private void writeLoop() {
			try (BufferedWriter w = new BufferedWriter(new OutputStreamWriter(sock.getOutputStream(), StandardCharsets.UTF_8))) {
				while (!closed) {
					String line = out.take();
					if (closed) break;
					w.write(line);
					w.write('\n');
					if (out.isEmpty()) w.flush();
				}
			} catch (IOException | InterruptedException ignored) {
			} finally {
				close();
			}
		}

		private void readLoop() {
			try (BufferedReader r = new BufferedReader(new InputStreamReader(sock.getInputStream(), StandardCharsets.UTF_8))) {
				String line;
				while (!closed && (line = r.readLine()) != null) {
					if (line.isBlank()) continue;
					JsonObject req;
					try {
						req = JsonParser.parseString(line).getAsJsonObject();
					} catch (Exception e) {
						if (!ready) {
							// Not our protocol (e.g. an HTTP request from a browser): hang up immediately.
							close();
							return;
						}
						respondError(JsonNull.INSTANCE, "invalid JSON");
						continue;
					}
					JsonElement id = req.has("id") ? req.get("id") : JsonNull.INSTANCE;
					String op = req.has("op") ? req.get("op").getAsString() : "";
					if (!ready) {
						if (!"hello".equals(op)) {
							close();
							return;
						}
						ready = true;
						JsonObject res = new JsonObject();
						res.addProperty("proto", BridgeMod.PROTOCOL);
						res.addProperty("mod", BridgeMod.MOD_ID);
						res.addProperty("minClickIntervalMs", config.minClickIntervalMs);
						res.addProperty("version", BridgeMod.version());
						com.google.gson.JsonArray features = new com.google.gson.JsonArray();
						features.add("lock");
						res.add("features", features);
						respondOk(id, res);
						continue;
					}
					handle(id, op, req);
				}
			} catch (IOException ignored) {
			} finally {
				close();
			}
		}

		private void handle(JsonElement id, String op, JsonObject req) {
			if ("lock".equals(op)) {
				// {"op":"lock","on":true,"ttlMs":15000,"message":"..."}: a lease, renewed by the controller
				boolean on = req.has("on") && req.get("on").getAsBoolean();
				long ttl = req.has("ttlMs") ? req.get("ttlMs").getAsLong() : 15_000L;
				String msg = req.has("message") && !req.get("message").isJsonNull() ? req.get("message").getAsString() : null;
				InputLock.set(this, on, ttl, msg);
				JsonObject res = new JsonObject();
				res.addProperty("locked", InputLock.active());
				respondOk(id, res);
				return;
			}
			try {
				if ("click".equals(op)) paceClick();
				Minecraft mc = Minecraft.getInstance();
				CompletableFuture<JsonObject> f = mc.submit((Supplier<JsonObject>) () -> Ops.handle(op, req));
				JsonObject res = f.get(config.opTimeoutMs, TimeUnit.MILLISECONDS);
				if ("click".equals(op)) LAST_CLICK_AT.set(System.currentTimeMillis());
				respondOk(id, res);
			} catch (ExecutionException e) {
				Throwable c = e.getCause() != null ? e.getCause() : e;
				if (!(c instanceof OpError)) BridgeLog.error("op '" + op + "' failed", c);
				respondError(id, c instanceof OpError ? c.getMessage() : c.toString());
			} catch (TimeoutException e) {
				respondError(id, "timed out waiting for the client thread");
			} catch (InterruptedException e) {
				Thread.currentThread().interrupt();
				respondError(id, "interrupted");
			} catch (Exception e) {
				BridgeLog.error("op '" + op + "' failed", e);
				respondError(id, e.toString());
			}
		}

		private void paceClick() throws InterruptedException {
			long wait = LAST_CLICK_AT.get() + config.minClickIntervalMs - System.currentTimeMillis();
			if (wait > 0) Thread.sleep(wait);
		}

		private void respondOk(JsonElement id, JsonObject result) {
			JsonObject o = new JsonObject();
			o.add("id", id);
			o.addProperty("ok", true);
			o.add("result", result == null ? new JsonObject() : result);
			send(GSON.toJson(o));
		}

		private void respondError(JsonElement id, String error) {
			JsonObject o = new JsonObject();
			o.add("id", id);
			o.addProperty("ok", false);
			o.addProperty("error", Redact.apply(error));
			send(GSON.toJson(o));
		}
	}
}
