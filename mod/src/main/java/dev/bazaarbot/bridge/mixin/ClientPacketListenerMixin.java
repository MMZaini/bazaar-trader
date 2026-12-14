package dev.bazaarbot.bridge.mixin;

import dev.bazaarbot.bridge.BridgeState;
import net.minecraft.client.multiplayer.ClientPacketListener;
import net.minecraft.network.protocol.game.ClientboundContainerSetContentPacket;
import net.minecraft.network.protocol.game.ClientboundContainerSetSlotPacket;
import net.minecraft.network.protocol.game.ClientboundOpenSignEditorPacket;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Injected at RETURN: the first (network-thread) call of each handler throws to re-schedule itself on the
 * client thread before reaching any return, so these callbacks only fire once, on the client thread,
 * after the packet has been applied.
 */
@Mixin(ClientPacketListener.class)
public abstract class ClientPacketListenerMixin {
	@Inject(method = "handleContainerContent", at = @At("RETURN"))
	private void bazaarbridge$onContent(ClientboundContainerSetContentPacket packet, CallbackInfo ci) {
		BridgeState.onContainerContent(packet.containerId(), packet.stateId());
	}

	@Inject(method = "handleContainerSetSlot", at = @At("RETURN"))
	private void bazaarbridge$onSlot(ClientboundContainerSetSlotPacket packet, CallbackInfo ci) {
		BridgeState.onContainerSlot(packet.getContainerId(), packet.getSlot());
	}

	@Inject(method = "handleOpenSignEditor", at = @At("RETURN"))
	private void bazaarbridge$onOpenSign(ClientboundOpenSignEditorPacket packet, CallbackInfo ci) {
		BridgeState.onOpenSign(packet.pos(), packet.slot());
	}
}
