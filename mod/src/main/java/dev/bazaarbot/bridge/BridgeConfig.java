package dev.bazaarbot.bridge;

import java.io.IOException;
import java.io.Reader;
import java.io.Writer;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Properties;

/** config/bazaarbridge.properties (created with defaults on first launch). JVM -D flags override the file. */
public final class BridgeConfig {
	public final int port;
	/** Minimum spacing between two slot clicks. Hypixel can kick for clicking menus too fast. */
	public final long minClickIntervalMs;
	/** How long a request may wait for the client thread before failing. */
	public final long opTimeoutMs;

	private BridgeConfig(int port, long minClickIntervalMs, long opTimeoutMs) {
		this.port = port;
		this.minClickIntervalMs = minClickIntervalMs;
		this.opTimeoutMs = opTimeoutMs;
	}

	static BridgeConfig load(Path file) {
		Properties p = new Properties();
		p.setProperty("port", "47821");
		p.setProperty("minClickIntervalMs", "150");
		p.setProperty("opTimeoutMs", "5000");
		try {
			if (Files.exists(file)) {
				try (Reader r = Files.newBufferedReader(file, StandardCharsets.UTF_8)) {
					p.load(r);
				}
			} else {
				Files.createDirectories(file.getParent());
				try (Writer w = Files.newBufferedWriter(file, StandardCharsets.UTF_8)) {
					p.store(w, "Bazaar Bridge settings. The server only ever binds to 127.0.0.1.");
				}
			}
		} catch (IOException e) {
			BridgeLog.error("could not read/write " + file + ", using defaults", e);
		}
		int port = Integer.getInteger("bazaarbridge.port", parseInt(p.getProperty("port"), 47821));
		long click = Long.getLong("bazaarbridge.minClickIntervalMs", parseLong(p.getProperty("minClickIntervalMs"), 150));
		long timeout = Long.getLong("bazaarbridge.opTimeoutMs", parseLong(p.getProperty("opTimeoutMs"), 5000));
		return new BridgeConfig(port, Math.max(0, click), Math.max(500, timeout));
	}

	private static int parseInt(String s, int def) {
		try {
			return Integer.parseInt(s.trim());
		} catch (Exception e) {
			return def;
		}
	}

	private static long parseLong(String s, long def) {
		try {
			return Long.parseLong(s.trim());
		} catch (Exception e) {
			return def;
		}
	}
}
