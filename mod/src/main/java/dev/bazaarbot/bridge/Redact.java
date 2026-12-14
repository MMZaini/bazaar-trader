package dev.bazaarbot.bridge;

import java.util.regex.Pattern;

/**
 * Replaces host names and IP addresses in every string the bridge emits (titles, item names, lore,
 * chat, sidebar, logs) with "&lt;host&gt;". The controller never needs to know which server the
 * client is on, so it is never told.
 */
public final class Redact {
	private static final Pattern IPV4 = Pattern.compile("\\b\\d{1,3}(?:\\.\\d{1,3}){3}(?::\\d{1,5})?\\b");
	private static final Pattern HOST = Pattern.compile(
		"(?i)\\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+"
			+ "(?:com|net|org|io|gg|me|co|uk|de|fr|eu|us|ca|au|xyz|club|world|network|games?|mc|pl|ru|br|nl|cc|tv"
			+ "|info|dev|fun|online|site|space|pro|host|live|land|one|biz|es|it|se|no|fi|dk|cz|sk|hu|ro|tr|jp|kr"
			+ "|cn|in|id|ph|vn|th|my|sg|nz|za|mx|ar|cl|pe|ly|to|sh|ws|ac|lol|win|top|vip|ovh|app|cloud|zone|red"
			+ "|blue|wtf|local|lan|internal)(?::\\d{1,5})?\\b");

	private Redact() {
	}

	private static final Pattern FORMAT = Pattern.compile("§.");

	/**
	 * Servers hide legacy formatting codes inside words (e.g. "www.hypixel.n§6et"), which would defeat the
	 * patterns, so codes are removed first. Callers never need them: everything is matched on plain text.
	 */
	public static String apply(String s) {
		if (s == null || s.isEmpty()) return s;
		String r = FORMAT.matcher(s).replaceAll("");
		r = IPV4.matcher(r).replaceAll(m -> m.group().startsWith("127.") ? m.group() : "<host>");
		return HOST.matcher(r).replaceAll("<host>");
	}
}
