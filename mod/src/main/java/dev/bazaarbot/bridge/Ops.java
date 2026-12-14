package dev.bazaarbot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import dev.bazaarbot.bridge.mixin.AbstractSignEditScreenAccessor;
import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.screens.Screen;
import net.minecraft.client.gui.screens.inventory.AbstractContainerScreen;
import net.minecraft.client.gui.screens.inventory.AbstractSignEditScreen;
import net.minecraft.client.multiplayer.ClientPacketListener;
import net.minecraft.world.inventory.AbstractContainerMenu;
import net.minecraft.world.inventory.ContainerInput;
import net.minecraft.world.item.ItemStack;

import java.util.Locale;

/** Request handlers. Always invoked on the client thread (see {@link BridgeServer}). */
final class Ops {
	private Ops() {
	}

	static JsonObject handle(String op, JsonObject req) {
		return switch (op) {
			case "ping" -> ping();
			case "state" -> Snapshot.full(bool(req, "lore", true), bool(req, "inv", true));
			case "click" -> click(req);
			case "command" -> command(req);
			case "sign" -> sign(req);
			case "close" -> close();
			case "sidebar" -> Snapshot.sidebar();
			case "chat" -> chat(req);
			case "entities" -> Entities.list(req);
			case "interact" -> Entities.interact(req);
			default -> throw new OpError("unknown op: " + op);
		};
	}

	private static JsonObject ping() {
		JsonObject o = new JsonObject();
		o.addProperty("t", System.currentTimeMillis());
		Minecraft mc = Minecraft.getInstance();
		o.addProperty("inGame", mc.player != null && mc.getConnection() != null);
		o.addProperty("chatLive", BridgeState.chatLive());
		o.addProperty("inputLock", InputLock.active());
		return o;
	}

	/**
	 * Guarded click: the click only happens if every expectation still holds at the moment of clicking,
	 * checked atomically on the client thread (no race with GUI refreshes between "look" and "click").
	 *
	 * <pre>{"op":"click","slot":15,"button":0,"mode":"PICKUP",
	 *  "expect":{"containerId":7,"title":"Enchanted Mithril","name":"Create Buy Order","exact":true}}</pre>
	 */
	private static JsonObject click(JsonObject req) {
		Minecraft mc = Minecraft.getInstance();
		if (mc.player == null || mc.gameMode == null) throw new OpError("not in game");
		Screen s = mc.gui.screen();
		if (!(s instanceof AbstractContainerScreen<?> acs)) throw new OpError("no container screen is open");
		AbstractContainerMenu menu = acs.getMenu();
		if (menu != mc.player.containerMenu) throw new OpError("open screen is not the player's active container");
		if (!req.has("slot")) throw new OpError("missing 'slot'");
		int slot = req.get("slot").getAsInt();
		int button = intOr(req, "button", 0);
		ContainerInput mode;
		try {
			mode = ContainerInput.valueOf(strOr(req, "mode", "PICKUP").toUpperCase(Locale.ROOT));
		} catch (IllegalArgumentException e) {
			throw new OpError("bad mode");
		}
		if (slot < 0 || slot >= menu.slots.size()) throw new OpError("slot " + slot + " out of range 0.." + (menu.slots.size() - 1));

		String title = Redact.apply(s.getTitle().getString());
		ItemStack st = menu.getSlot(slot).getItem();
		String name = st.isEmpty() ? "" : Redact.apply(st.getHoverName().getString());

		JsonObject expect = req.has("expect") && req.get("expect").isJsonObject() ? req.getAsJsonObject("expect") : new JsonObject();
		boolean exact = bool(expect, "exact", false);
		if (expect.has("containerId") && expect.get("containerId").getAsInt() != menu.containerId) {
			throw new OpError("guard: containerId is " + menu.containerId + ", expected " + expect.get("containerId").getAsInt());
		}
		if (expect.has("title") && !textMatches(title, expect.get("title").getAsString(), false)) {
			throw new OpError("guard: title is '" + title + "', expected '" + expect.get("title").getAsString() + "'");
		}
		if (expect.has("name") && !textMatches(name, expect.get("name").getAsString(), exact)) {
			throw new OpError("guard: slot " + slot + " is '" + name + "', expected '" + expect.get("name").getAsString() + "'");
		}
		if (expect.has("sbid")) {
			String want = expect.get("sbid").getAsString();
			String have = Snapshot.item(st, false).has("sbid") ? Snapshot.item(st, false).get("sbid").getAsString() : "";
			if (!want.equals(have)) throw new OpError("guard: slot " + slot + " sbid is '" + have + "', expected '" + want + "'");
		}
		if (!menu.getCarried().isEmpty() && !bool(req, "allowCarried", false)) {
			throw new OpError("cursor is holding an item; refusing to click");
		}

		mc.gameMode.handleContainerInput(menu.containerId, slot, button, mode, mc.player);

		JsonObject o = new JsonObject();
		o.addProperty("containerId", menu.containerId);
		o.addProperty("stateId", menu.getStateId());
		o.addProperty("slot", slot);
		o.addProperty("name", name);
		o.addProperty("title", title);
		return o;
	}

	private static JsonObject command(JsonObject req) {
		Minecraft mc = Minecraft.getInstance();
		ClientPacketListener conn = mc.getConnection();
		if (conn == null || mc.player == null) throw new OpError("not in game");
		String text = strOr(req, "text", "").trim();
		if (text.startsWith("/")) text = text.substring(1);
		if (text.isEmpty()) throw new OpError("empty command");
		conn.sendCommand(text);
		JsonObject o = new JsonObject();
		o.addProperty("sent", true);
		return o;
	}

	/**
	 * Fill the open sign editor and submit it through the vanilla path (setMessage + onClose, which sends
	 * the sign-update packet with the server's own position and side). Either {"line":0,"text":"64"} or
	 * {"lines":["64",null,null,null]} (null = keep the server's prefilled text).
	 */
	private static JsonObject sign(JsonObject req) {
		Minecraft mc = Minecraft.getInstance();
		Screen s = mc.gui.screen();
		if (!(s instanceof AbstractSignEditScreen)) throw new OpError("no sign editor is open");
		AbstractSignEditScreenAccessor acc = (AbstractSignEditScreenAccessor) s;
		if (req.has("lines") && req.get("lines").isJsonArray()) {
			JsonArray a = req.getAsJsonArray("lines");
			for (int i = 0; i < Math.min(4, a.size()); i++) {
				JsonElement e = a.get(i);
				if (e != null && !e.isJsonNull()) acc.bazaarbridge$setMessage(i, e.getAsString());
			}
		} else {
			int line = intOr(req, "line", 0);
			if (line < 0 || line > 3) throw new OpError("line must be 0..3");
			acc.bazaarbridge$setMessage(line, strOr(req, "text", ""));
		}
		JsonArray sent = new JsonArray();
		for (String l : acc.bazaarbridge$getMessages()) sent.add(Redact.apply(l == null ? "" : l));
		boolean submit = bool(req, "submit", true);
		if (submit) s.onClose();
		JsonObject o = new JsonObject();
		o.add("lines", sent);
		o.addProperty("submitted", submit);
		return o;
	}

	private static JsonObject close() {
		Minecraft mc = Minecraft.getInstance();
		Screen s = mc.gui.screen();
		JsonObject o = new JsonObject();
		o.addProperty("closed", s != null);
		if (s == null) return o;
		o.add("was", Snapshot.screenHeader(s));
		if (s instanceof AbstractContainerScreen<?> && mc.player != null) {
			mc.player.closeContainer();
		} else if (s instanceof AbstractSignEditScreen) {
			s.onClose();
		} else {
			// never dismiss other screens (disconnect reason, pause menu, title...): the player must see them
			o.addProperty("closed", false);
		}
		return o;
	}

	private static JsonObject chat(JsonObject req) {
		long since = req.has("since") ? req.get("since").getAsLong() : 0L;
		int limit = intOr(req, "limit", 200);
		JsonObject o = new JsonObject();
		o.add("messages", BridgeState.chatSince(since, Math.max(1, limit)));
		o.addProperty("chatSeq", BridgeState.chatSeq());
		return o;
	}

	// ---- helpers ----

	private static boolean textMatches(String have, String want, boolean exact) {
		String h = strip(have).toLowerCase(Locale.ROOT);
		String w = strip(want).toLowerCase(Locale.ROOT);
		return exact ? h.equals(w) : h.contains(w);
	}

	/** Remove legacy formatting codes that servers sometimes embed in literal text. */
	static String strip(String s) {
		return s == null ? "" : s.replaceAll("§.", "").trim();
	}

	private static boolean bool(JsonObject o, String k, boolean def) {
		return o.has(k) && !o.get(k).isJsonNull() ? o.get(k).getAsBoolean() : def;
	}

	private static int intOr(JsonObject o, String k, int def) {
		return o.has(k) && !o.get(k).isJsonNull() ? o.get(k).getAsInt() : def;
	}

	private static String strOr(JsonObject o, String k, String def) {
		return o.has(k) && !o.get(k).isJsonNull() ? o.get(k).getAsString() : def;
	}
}
