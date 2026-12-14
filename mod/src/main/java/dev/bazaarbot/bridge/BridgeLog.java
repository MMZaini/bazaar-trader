package dev.bazaarbot.bridge;

import java.io.BufferedWriter;
import java.io.IOException;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.nio.file.StandardOpenOption;
import java.time.LocalDateTime;
import java.time.format.DateTimeFormatter;

/**
 * The mod's own log file (<gameDir>/bazaarbridge/bridge.log), so the bridge can be debugged without
 * reading the game's latest.log. Only bridge activity is written here; chat text is never logged.
 */
public final class BridgeLog {
	private static final Object LOCK = new Object();
	private static final DateTimeFormatter TS = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss.SSS");
	private static final long MAX_BYTES = 5L * 1024 * 1024;
	private static volatile Path file;

	private BridgeLog() {
	}

	static void init(Path dir) {
		try {
			Files.createDirectories(dir);
			Path f = dir.resolve("bridge.log");
			if (Files.exists(f) && Files.size(f) > MAX_BYTES) {
				Files.move(f, dir.resolve("bridge.log.1"), StandardCopyOption.REPLACE_EXISTING);
			}
			file = f;
			info("---- Bazaar Bridge starting ----");
		} catch (IOException ignored) {
			// logging is best-effort
		}
	}

	public static void info(String msg) {
		write("INFO", msg, null);
	}

	public static void warn(String msg) {
		write("WARN", msg, null);
	}

	public static void error(String msg, Throwable t) {
		write("ERROR", msg, t);
	}

	private static void write(String level, String msg, Throwable t) {
		Path f = file;
		if (f == null) return;
		StringBuilder sb = new StringBuilder();
		sb.append(LocalDateTime.now().format(TS)).append(" [").append(level).append("] ").append(Redact.apply(msg));
		if (t != null) {
			StringWriter sw = new StringWriter();
			t.printStackTrace(new PrintWriter(sw));
			sb.append(System.lineSeparator()).append(Redact.apply(sw.toString()));
		}
		sb.append(System.lineSeparator());
		synchronized (LOCK) {
			try (BufferedWriter w = Files.newBufferedWriter(f, StandardCharsets.UTF_8,
				StandardOpenOption.CREATE, StandardOpenOption.APPEND)) {
				w.write(sb.toString());
			} catch (IOException ignored) {
				// best-effort
			}
		}
	}
}
