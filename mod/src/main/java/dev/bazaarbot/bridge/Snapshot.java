package dev.bazaarbot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonObject;
import dev.bazaarbot.bridge.mixin.AbstractSignEditScreenAccessor;
import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.screens.Screen;
import net.minecraft.client.gui.screens.inventory.AbstractContainerScreen;
import net.minecraft.client.gui.screens.inventory.AbstractSignEditScreen;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.core.BlockPos;
import net.minecraft.core.NonNullList;
import net.minecraft.core.component.DataComponents;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.network.chat.Component;
import net.minecraft.world.entity.player.Inventory;
import net.minecraft.world.inventory.AbstractContainerMenu;
import net.minecraft.world.inventory.ChestMenu;
import net.minecraft.world.inventory.Slot;
import net.minecraft.world.item.ItemStack;
import net.minecraft.world.item.component.CustomData;
import net.minecraft.world.item.component.ItemLore;
import net.minecraft.world.scores.DisplaySlot;
import net.minecraft.world.scores.Objective;
import net.minecraft.world.scores.PlayerScoreEntry;
import net.minecraft.world.scores.PlayerTeam;
import net.minecraft.world.scores.Scoreboard;

import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/** Builds JSON views of client state. Must run on the client thread. All text passes through {@link Redact}. */
public final class Snapshot {
	private Snapshot() {
	}

	static JsonObject full(boolean lore, boolean inventory) {
		Minecraft mc = Minecraft.getInstance();
		LocalPlayer p = mc.player;
		Screen s = mc.gui.screen();
		JsonObject o = new JsonObject();
		o.addProperty("inGame", p != null && mc.getConnection() != null);
		o.addProperty("seq", BridgeState.UPDATE_SEQ.get());
		o.addProperty("chatSeq", BridgeState.chatSeq());
		o.add("screen", screenHeader(s));
		if (s instanceof AbstractContainerScreen<?> acs && p != null) {
			o.add("container", container(acs.getMenu(), p, lore));
		}
		if (s instanceof AbstractSignEditScreen sign) {
			o.add("sign", sign(sign));
		}
		if (p != null) {
			if (inventory) o.add("inventory", inventory(p));
			ItemStack carried = p.containerMenu.getCarried();
			if (!carried.isEmpty()) o.add("carried", item(carried, false));
		}
		return o;
	}

	public static JsonObject screenHeader(Screen s) {
		JsonObject o = new JsonObject();
		if (s == null) {
			o.addProperty("type", "none");
			return o;
		}
		o.addProperty("cls", s.getClass().getSimpleName());
		Component title = s.getTitle();
		o.addProperty("title", title == null ? "" : Redact.apply(title.getString()));
		if (s instanceof AbstractContainerScreen<?> acs) {
			o.addProperty("type", "container");
			AbstractContainerMenu m = acs.getMenu();
			o.addProperty("containerId", m.containerId);
			if (m instanceof ChestMenu cm) o.addProperty("rows", cm.getRowCount());
		} else if (s instanceof AbstractSignEditScreen) {
			o.addProperty("type", "sign");
		} else {
			o.addProperty("type", "other");
		}
		return o;
	}

	static JsonObject container(AbstractContainerMenu menu, LocalPlayer p, boolean lore) {
		JsonObject o = new JsonObject();
		o.addProperty("containerId", menu.containerId);
		o.addProperty("stateId", menu.getStateId());
		o.addProperty("totalSlots", menu.slots.size());
		Inventory inv = p.getInventory();
		int size = 0;
		JsonArray slots = new JsonArray();
		for (Slot sl : menu.slots) {
			if (sl.container == inv) continue; // player inventory part of the menu is reported separately
			size++;
			ItemStack st = sl.getItem();
			if (st.isEmpty()) continue;
			JsonObject it = item(st, lore);
			it.addProperty("i", sl.index);
			slots.add(it);
		}
		o.addProperty("size", size);
		o.add("slots", slots);
		return o;
	}

	static JsonObject inventory(LocalPlayer p) {
		Inventory inv = p.getInventory();
		NonNullList<ItemStack> items = inv.getNonEquipmentItems();
		Map<Integer, Integer> menuIndex = new HashMap<>();
		for (Slot sl : p.containerMenu.slots) {
			if (sl.container == inv) menuIndex.put(sl.getContainerSlot(), sl.index);
		}
		JsonObject o = new JsonObject();
		JsonArray arr = new JsonArray();
		int free = 0;
		for (int k = 0; k < items.size(); k++) {
			ItemStack st = items.get(k);
			if (st.isEmpty()) {
				free++;
				continue;
			}
			JsonObject it = item(st, false);
			it.addProperty("inv", k);
			it.addProperty("max", st.getMaxStackSize());
			Integer mi = menuIndex.get(k);
			if (mi != null) it.addProperty("i", mi);
			arr.add(it);
		}
		o.addProperty("size", items.size());
		o.addProperty("free", free);
		o.add("items", arr);
		return o;
	}

	static JsonObject sign(AbstractSignEditScreen s) {
		JsonObject o = new JsonObject();
		String[] lines = ((AbstractSignEditScreenAccessor) s).bazaarbridge$getMessages();
		JsonArray arr = new JsonArray();
		for (String l : lines) arr.add(Redact.apply(l == null ? "" : l));
		o.add("lines", arr);
		o.addProperty("front", BridgeState.signFront);
		BlockPos pos = BridgeState.signPos;
		o.addProperty("hasPos", pos != null);
		return o;
	}

	static JsonObject item(ItemStack st, boolean lore) {
		JsonObject o = new JsonObject();
		o.addProperty("id", BuiltInRegistries.ITEM.getKey(st.getItem()).toString());
		o.addProperty("count", st.getCount());
		o.addProperty("name", Redact.apply(st.getHoverName().getString()));
		CustomData cd = st.get(DataComponents.CUSTOM_DATA);
		if (cd != null && !cd.isEmpty()) {
			cd.copyTag().getString("id").ifPresent(v -> o.addProperty("sbid", v));
		}
		if (lore) {
			JsonArray arr = new JsonArray();
			ItemLore il = st.get(DataComponents.LORE);
			if (il != null) {
				for (Component c : il.lines()) arr.add(Redact.apply(c.getString()));
			}
			o.add("lore", arr);
		}
		return o;
	}

	/** Sidebar scoreboard lines, top to bottom, ordered exactly like the vanilla renderer. */
	static JsonObject sidebar() {
		Minecraft mc = Minecraft.getInstance();
		JsonObject o = new JsonObject();
		JsonArray lines = new JsonArray();
		o.add("lines", lines);
		if (mc.level == null) return o;
		Scoreboard sb = mc.level.getScoreboard();
		Objective obj = sb.getDisplayObjective(DisplaySlot.SIDEBAR);
		if (obj == null) return o;
		o.addProperty("title", Redact.apply(obj.getDisplayName().getString()));
		List<PlayerScoreEntry> entries = sb.listPlayerScores(obj).stream()
			.filter(e -> !e.isHidden())
			.sorted(Comparator.comparingInt(PlayerScoreEntry::value).reversed()
				.thenComparing(PlayerScoreEntry::owner, String.CASE_INSENSITIVE_ORDER))
			.limit(15)
			.toList();
		for (PlayerScoreEntry e : entries) {
			Component name = e.display() != null
				? e.display()
				: PlayerTeam.formatNameForTeam(sb.getPlayersTeam(e.owner()), e.ownerName());
			lines.add(Redact.apply(name.getString()));
		}
		return o;
	}
}
