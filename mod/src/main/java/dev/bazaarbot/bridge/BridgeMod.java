package dev.bazaarbot.bridge;

import com.google.gson.JsonObject;
import net.fabricmc.api.ClientModInitializer;
import net.fabricmc.fabric.api.client.event.lifecycle.v1.ClientLifecycleEvents;
import net.fabricmc.fabric.api.client.message.v1.ClientReceiveMessageEvents;
import net.fabricmc.fabric.api.client.networking.v1.ClientPlayConnectionEvents;
import net.fabricmc.fabric.api.client.rendering.v1.hud.HudElementRegistry;
import net.fabricmc.fabric.api.client.screen.v1.ScreenEvents;
import net.fabricmc.loader.api.FabricLoader;
import net.minecraft.resources.Identifier;

/**
 * Bazaar Bridge: a thin, loopback-only "eyes and hands" API for the Python bazaar bot.
 *
 * The mod deliberately contains no trading logic. It only:
 *  - reports state (open screen, container slots with name/lore, inventory, sign lines, sidebar, chat),
 *  - performs primitive actions (guarded slot clicks, commands, sign submission, closing screens),
 *  - pushes events (screen changes, container updates, sign editor opened, chat).
 * All decisions live in Python so they can change without restarting Minecraft.
 */
public final class BridgeMod implements ClientModInitializer {
	public static final String MOD_ID = "bazaarbridge";
	public static final int PROTOCOL = 1;

	private static volatile BridgeServer server;
	private static volatile BridgeConfig config;

	@Override
	public void onInitializeClient() {
		BridgeLog.init(FabricLoader.getInstance().getGameDir().resolve(MOD_ID));
		config = BridgeConfig.load(FabricLoader.getInstance().getConfigDir().resolve(MOD_ID + ".properties"));
		server = new BridgeServer(config);
		server.start();

		ClientReceiveMessageEvents.GAME.register(BridgeState::onGameMessage);
		ClientPlayConnectionEvents.JOIN.register((handler, sender, client) -> BridgeState.onConnection(true));
		ClientPlayConnectionEvents.DISCONNECT.register((handler, client) -> BridgeState.onConnection(false));
		ClientLifecycleEvents.CLIENT_STARTED.register(client -> preloadMixinTargets());
		// "bot is running" banner while the input lock is on: in game (HUD) and on top of every screen
		HudElementRegistry.addLast(Identifier.fromNamespaceAndPath(MOD_ID, "input_lock"), InputLock::drawBanner);
		ScreenEvents.AFTER_INIT.register((client, screen, w, h) ->
				ScreenEvents.afterExtract(screen).register((s, g) -> InputLock.drawBanner(g)));
		ClientLifecycleEvents.CLIENT_STOPPING.register(client -> {
			BridgeServer s = server;
			if (s != null) s.stop();
		});
	}

	public static BridgeConfig config() {
		return config;
	}

	public static String version() {
		return FabricLoader.getInstance().getModContainer(MOD_ID)
				.map(c -> c.getMetadata().getVersion().getFriendlyString()).orElse("?");
	}

	/** Push an event to every connected controller. Safe to call from any thread, and before the server exists. */
	public static void emit(String type, JsonObject data) {
		BridgeServer s = server;
		if (s != null) s.broadcastEvent(type, data);
	}

	/**
	 * Load the classes our mixins target right after startup, so a broken mixin fails loudly at launch
	 * instead of later, in the middle of a trade. (Loading without initialising is enough to apply mixins.)
	 */
	private static void preloadMixinTargets() {
		ClassLoader cl = BridgeMod.class.getClassLoader();
		String[] targets = {
			"net.minecraft.client.multiplayer.ClientPacketListener",
			"net.minecraft.client.gui.screens.inventory.AbstractSignEditScreen",
			"net.minecraft.client.gui.Gui",
			"net.minecraft.client.MouseHandler",
			"net.minecraft.client.KeyboardHandler",
			"net.minecraft.world.entity.Display$TextDisplay"
		};
		for (String name : targets) {
			try {
				Class.forName(name, false, cl);
			} catch (Throwable t) {
				BridgeLog.error("mixin target failed to load: " + name, t);
				throw new IllegalStateException("Bazaar Bridge: mixin target failed to load: " + name, t);
			}
		}
		BridgeLog.info("mixin targets loaded OK; listening on 127.0.0.1:" + config.port);
	}
}
