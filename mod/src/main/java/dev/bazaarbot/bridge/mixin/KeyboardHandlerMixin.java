package dev.bazaarbot.bridge.mixin;

import dev.bazaarbot.bridge.InputLock;
import net.minecraft.client.KeyboardHandler;
import net.minecraft.client.input.CharacterEvent;
import net.minecraft.client.input.KeyEvent;
import net.minecraft.client.input.PreeditEvent;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/** Ignores the player's keyboard while the bot holds the input lock (keys, typed text, IME input). */
@Mixin(KeyboardHandler.class)
public abstract class KeyboardHandlerMixin {
	@Inject(method = "keyPress", at = @At("HEAD"), cancellable = true)
	private void bazaarbridge$keyPress(long window, int action, KeyEvent event, CallbackInfo ci) {
		if (InputLock.active()) ci.cancel();
	}

	@Inject(method = "charTyped", at = @At("HEAD"), cancellable = true)
	private void bazaarbridge$charTyped(long window, CharacterEvent event, CallbackInfo ci) {
		if (InputLock.active()) ci.cancel();
	}

	@Inject(method = "textInput", at = @At("HEAD"), cancellable = true)
	private void bazaarbridge$textInput(long window, String text, CallbackInfo ci) {
		if (InputLock.active()) ci.cancel();
	}

	@Inject(method = "textEditing", at = @At("HEAD"), cancellable = true)
	private void bazaarbridge$textEditing(long window, PreeditEvent event, CallbackInfo ci) {
		if (InputLock.active()) ci.cancel();
	}
}
