package dev.bazaarbot.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonObject;
import dev.bazaarbot.bridge.mixin.TextDisplayAccessor;
import net.minecraft.client.Minecraft;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.network.chat.Component;
import net.minecraft.world.InteractionHand;
import net.minecraft.world.InteractionResult;
import net.minecraft.world.entity.Display;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.decoration.ArmorStand;
import net.minecraft.world.phys.EntityHitResult;
import net.minecraft.world.phys.Vec3;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;

/** Nearby-entity listing and NPC interaction (right-click), e.g. the Bazaar NPC in the hub. Client thread only. */
final class Entities {
	private Entities() {
	}

	/** Visible label of an entity: text-display text, else custom name, else name. */
	static String label(Entity e) {
		if (e instanceof Display.TextDisplay td) {
			Component t = ((TextDisplayAccessor) td).bazaarbridge$getText();
			if (t != null) return Redact.apply(t.getString());
		}
		if (e.hasCustomName() && e.getCustomName() != null) return Redact.apply(e.getCustomName().getString());
		return Redact.apply(e.getName().getString());
	}

	static boolean isHologram(Entity e) {
		return e instanceof ArmorStand || e instanceof Display || e.isInvisible();
	}

	static JsonObject list(JsonObject req) {
		Minecraft mc = Minecraft.getInstance();
		LocalPlayer p = mc.player;
		if (p == null || mc.level == null) throw new OpError("not in game");
		double maxDist = req.has("maxDist") ? req.get("maxDist").getAsDouble() : 8.0;
		String filter = req.has("name") ? norm(req.get("name").getAsString()) : "";
		List<Entity> found = new ArrayList<>();
		for (Entity e : mc.level.entitiesForRendering()) {
			if (e == p || e.distanceTo(p) > maxDist) continue;
			if (!filter.isEmpty() && !norm(label(e)).contains(filter)) continue;
			found.add(e);
		}
		found.sort(Comparator.comparingDouble(e -> e.distanceTo(p)));
		JsonArray arr = new JsonArray();
		for (Entity e : found) {
			JsonObject o = new JsonObject();
			o.addProperty("id", e.getId());
			o.addProperty("type", BuiltInRegistries.ENTITY_TYPE.getKey(e.getType()).toString());
			o.addProperty("label", label(e));
			o.addProperty("hologram", isHologram(e));
			o.addProperty("dist", Math.round(e.distanceTo(p) * 100) / 100.0);
			Vec3 d = e.position().subtract(p.position());
			o.addProperty("dx", Math.round(d.x * 10) / 10.0);
			o.addProperty("dy", Math.round(d.y * 10) / 10.0);
			o.addProperty("dz", Math.round(d.z * 10) / 10.0);
			arr.add(o);
		}
		JsonObject res = new JsonObject();
		res.add("entities", arr);
		return res;
	}

	/**
	 * Right-click an entity: by "entityId", else the closest NPC labelled "name" (a non-hologram entity whose
	 * own label matches, or the body standing under a matching hologram), else the crosshair entity.
	 */
	static JsonObject interact(JsonObject req) {
		Minecraft mc = Minecraft.getInstance();
		LocalPlayer p = mc.player;
		if (p == null || mc.level == null || mc.gameMode == null) throw new OpError("not in game");
		if (mc.gui.screen() != null) throw new OpError("a screen is open; close it before interacting");
		double maxDist = req.has("maxDist") ? req.get("maxDist").getAsDouble() : 4.5;
		Entity target;
		if (req.has("entityId")) {
			target = mc.level.getEntity(req.get("entityId").getAsInt());
		} else if (req.has("name")) {
			target = findNpc(mc, p, norm(req.get("name").getAsString()), maxDist);
		} else {
			target = mc.crosshairPickEntity;
		}
		if (target == null) throw new OpError("no matching entity within " + maxDist + " blocks");
		double dist = target.distanceTo(p);
		if (dist > maxDist) throw new OpError("entity is " + Math.round(dist * 10) / 10.0 + " blocks away (max " + maxDist + ")");

		// Face the target like a real click would, then send the vanilla interact packet.
		Vec3 eye = p.getEyePosition();
		Vec3 aim = target.getBoundingBox().getCenter();
		double dx = aim.x - eye.x, dy = aim.y - eye.y, dz = aim.z - eye.z;
		p.setYRot((float) (Math.toDegrees(Math.atan2(dz, dx)) - 90.0));
		p.setXRot((float) (-Math.toDegrees(Math.atan2(dy, Math.sqrt(dx * dx + dz * dz)))));
		InteractionResult r = mc.gameMode.interact(p, target, new EntityHitResult(target, aim), InteractionHand.MAIN_HAND);

		JsonObject o = new JsonObject();
		o.addProperty("entityId", target.getId());
		o.addProperty("label", label(target));
		o.addProperty("type", BuiltInRegistries.ENTITY_TYPE.getKey(target.getType()).toString());
		o.addProperty("dist", Math.round(dist * 100) / 100.0);
		o.addProperty("result", String.valueOf(r));
		return o;
	}

	private static Entity findNpc(Minecraft mc, LocalPlayer p, String q, double maxDist) {
		List<Entity> all = new ArrayList<>();
		for (Entity e : mc.level.entitiesForRendering()) {
			if (e != p && e.distanceTo(p) <= maxDist + 4) all.add(e);
		}
		all.sort(Comparator.comparingDouble(e -> e.distanceTo(p)));
		List<Entity> holograms = new ArrayList<>();
		for (Entity e : all) {
			if (!norm(label(e)).contains(q)) continue;
			if (!isHologram(e)) {
				if (e.distanceTo(p) <= maxDist) return e;
			} else {
				holograms.add(e);
			}
		}
		for (Entity h : holograms) {
			Vec3 hp = h.position();
			for (Entity b : all) {
				if (isHologram(b)) continue;
				Vec3 bp = b.position();
				double horiz = Math.hypot(bp.x - hp.x, bp.z - hp.z);
				if (horiz <= 1.2 && bp.y <= hp.y + 0.5 && bp.y >= hp.y - 4.0 && b.distanceTo(p) <= maxDist) return b;
			}
		}
		for (Entity h : holograms) {
			if (h.distanceTo(p) <= maxDist) return h; // some servers make the hologram itself clickable
		}
		return null;
	}

	private static String norm(String s) {
		return Ops.strip(s).toLowerCase(Locale.ROOT);
	}
}
