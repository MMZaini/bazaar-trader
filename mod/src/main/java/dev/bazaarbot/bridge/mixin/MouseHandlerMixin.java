package dev.bazaarbot.bridge.mixin;

import dev.bazaarbot.bridge.InputLock;
import net.minecraft.client.MouseHandler;
import net.minecraft.client.input.MouseButtonInfo;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/** Ignores the player's mouse while the bot holds the input lock (clicks, scrolling, movement, grabbing). */
@Mixin(MouseHandler.class)
public abstract class MouseHandlerMixin {
	@Inject(method = "onButton", at = @At("HEAD"), cancellable = true)
	private void bazaarbridge$onButton(long window, MouseButtonInfo info, int action, CallbackInfo ci) {
		if (InputLock.active()) ci.cancel();
	}

	@Inject(method = "onScroll", at = @At("HEAD"), cancellable = true)
	private void bazaarbridge$onScroll(long window, double dx, double dy, CallbackInfo ci) {
		if (InputLock.active()) ci.cancel();
	}

	@Inject(method = "onMove", at = @At("HEAD"), cancellable = true)
	private void bazaarbridge$onMove(long window, double x, double y, double dx, double dy, CallbackInfo ci) {
		if (InputLock.active()) ci.cancel();
	}

	@Inject(method = "grabMouse", at = @At("HEAD"), cancellable = true)
	private void bazaarbridge$grabMouse(CallbackInfo ci) {
		if (InputLock.active()) ci.cancel();
	}
}
