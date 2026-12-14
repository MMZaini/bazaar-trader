package dev.bazaarbot.bridge;

/** An expected, user-facing failure of a bridge operation (bad arguments, wrong screen, guard mismatch). */
public final class OpError extends RuntimeException {
	public OpError(String message) {
		super(message, null, false, false);
	}
}
