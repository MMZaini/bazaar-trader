package dev.bazaarbot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonObject;
import net.minecraft.client.gui.screens.Screen;
import net.minecraft.core.BlockPos;
import net.minecraft.network.chat.Component;
import net.minecraft.world.level.block.entity.SignTextSlot;

import java.util.ArrayDeque;
import java.util.concurrent.atomic.AtomicLong;

/** Event sources (called from mixins / Fabric events on the client thread) plus a small chat history. */
public final class BridgeState {
	/** Bumped on every container content/slot packet; lets the controller detect "something changed". */
	public static final AtomicLong UPDATE_SEQ = new AtomicLong();

	private static final int CHAT_MAX = 500;
	private static final ArrayDeque<JsonObject> CHAT = new ArrayDeque<>();
	private static long chatSeq;

	static volatile BlockPos signPos;
	static volatile boolean signFront = true;

	private BridgeState() {
	}

	public static void onScreen(Screen screen) {
		JsonObject d = Snapshot.screenHeader(screen);
		d.addProperty("seq", UPDATE_SEQ.incrementAndGet());
		BridgeMod.emit("screen", d);
	}

	public static void onContainerContent(int containerId, int stateId) {
		JsonObject d = new JsonObject();
		d.addProperty("kind", "content");
		d.addProperty("containerId", containerId);
		d.addProperty("stateId", stateId);
		d.addProperty("seq", UPDATE_SEQ.incrementAndGet());
		BridgeMod.emit("update", d);
	}

	public static void onContainerSlot(int containerId, int slot) {
		JsonObject d = new JsonObject();
		d.addProperty("kind", "slot");
		d.addProperty("containerId", containerId);
		d.addProperty("slot", slot);
		d.addProperty("seq", UPDATE_SEQ.incrementAndGet());
		BridgeMod.emit("update", d);
	}

	public static void onOpenSign(BlockPos pos, SignTextSlot slot) {
		signPos = pos;
		signFront = slot != SignTextSlot.BACK;
		JsonObject d = new JsonObject();
		d.addProperty("front", signFront);
		d.addProperty("seq", UPDATE_SEQ.incrementAndGet());
		BridgeMod.emit("sign", d);
	}

	/**
	 * The first chat lines after joining a server can identify the server (welcome/MOTD lines), and the
	 * user asked that they never be read: they are dropped here, before storage or emission.
	 */
	private static final int SKIP_AFTER_JOIN = 20;
	private static int sinceJoin = 0;
	private static String lastOverlay = "";

	public static void onGameMessage(Component message, boolean overlay) {
		String text = Redact.apply(message.getString());
		if (overlay) {
			// Action bar: emitted only when it changes, never stored (it repeats every second).
			if (!text.equals(lastOverlay)) {
				lastOverlay = text;
				JsonObject d = new JsonObject();
				d.addProperty("text", text);
				BridgeMod.emit("actionbar", d);
			}
			return;
		}
		if (sinceJoin < SKIP_AFTER_JOIN) {
			sinceJoin++;
			return;
		}
		JsonObject d = new JsonObject();
		synchronized (CHAT) {
			d.addProperty("seq", ++chatSeq);
			d.addProperty("t", System.currentTimeMillis());
			d.addProperty("text", text);
			CHAT.addLast(d);
			while (CHAT.size() > CHAT_MAX) CHAT.removeFirst();
		}
		BridgeMod.emit("chat", d);
	}

	/** False while the first chat lines after joining are still being dropped. */
	public static boolean chatLive() {
		return sinceJoin >= SKIP_AFTER_JOIN;
	}

	public static void onConnection(boolean joined) {
		if (joined) sinceJoin = 0;
		BridgeLog.info(joined ? "joined a server" : "disconnected from the server");
		JsonObject d = new JsonObject();
		d.addProperty("joined", joined);
		BridgeMod.emit("connection", d);
	}

	public static long chatSeq() {
		synchronized (CHAT) {
			return chatSeq;
		}
	}

	public static JsonArray chatSince(long since, int limit) {
		JsonArray out = new JsonArray();
		synchronized (CHAT) {
			for (JsonObject m : CHAT) {
				if (m.get("seq").getAsLong() > since) out.add(m.deepCopy());
			}
		}
		while (out.size() > limit) out.remove(0);
		return out;
	}
}
