package dev.bazaarbot.bridge;

import net.minecraft.client.KeyMapping;
import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.Font;
import net.minecraft.client.gui.GuiGraphicsExtractor;

/**
 * While the bot trades, the player's own mouse and keyboard input is ignored (see the input mixins), so a stray
 * click or key press can't disturb a trade. The bot's own actions don't go through the mouse or keyboard, so
 * they are unaffected.
 *
 * The lock always fails open:
 *  - it belongs to one controller connection and is dropped when that connection closes (bot stopped, crashed
 *    or killed);
 *  - it is a lease: it expires unless the controller renews it;
 *  - it only applies while in a world, never on the title, disconnect or loading screens.
 */
public final class InputLock {
	private static volatile Object owner;
	private static volatile long expiresAt;
	private static volatile String message = "Pause or stop the bot in the Bazaar Trader window to use Minecraft.";

	private InputLock() {
	}

	/** Lock (or renew) for {@code ttlMs}, or unlock. Called from a bridge connection thread. */
	public static void set(Object conn, boolean on, long ttlMs, String msg) {
		if (!on) {
			if (owner != null) BridgeLog.info("input lock off");
			owner = null;
			expiresAt = 0;
			return;
		}
		boolean was = active();
		if (msg != null && !msg.isBlank()) message = msg;
		owner = conn;
		expiresAt = System.currentTimeMillis() + Math.max(2000L, Math.min(ttlMs, 120_000L));
		if (!was) {
			BridgeLog.info("input lock on");
			Minecraft mc = Minecraft.getInstance();
			mc.execute(() -> {
				KeyMapping.releaseAll();          // a key held down now would otherwise stay "pressed"
				mc.mouseHandler.releaseMouse();   // give the cursor back; it can't be grabbed while locked
			});
		}
	}

	/** The controller that set the lock disconnected: drop it. */
	public static void releaseIfOwner(Object conn) {
		if (owner == conn && conn != null) {
			owner = null;
			expiresAt = 0;
			BridgeLog.info("input lock released (controller disconnected)");
		}
	}

	public static boolean active() {
		if (owner == null || System.currentTimeMillis() > expiresAt) return false;
		Minecraft mc = Minecraft.getInstance();
		return mc.player != null && mc.level != null;
	}

	/** A banner at the top of the screen while locked (HUD and every screen). */
	public static void drawBanner(GuiGraphicsExtractor g) {
		if (!active()) return;
		Font font = Minecraft.getInstance().font;
		String title = "Bazaar Trader is running - your mouse and keyboard are locked";
		String hint = message;
		int w = g.guiWidth();
		int boxW = Math.max(font.width(title), font.width(hint)) + 16;
		int x0 = (w - boxW) / 2;
		g.fill(x0, 2, x0 + boxW, 28, 0xC0101010);
		g.fill(x0, 2, x0 + boxW, 3, 0xFFE0A93B);
		g.centeredText(font, title, w / 2, 6, 0xFFE0A93B);
		g.centeredText(font, hint, w / 2, 17, 0xFFD8D8D8);
	}
}
