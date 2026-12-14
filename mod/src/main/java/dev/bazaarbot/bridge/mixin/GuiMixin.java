package dev.bazaarbot.bridge.mixin;

import dev.bazaarbot.bridge.BridgeState;
import net.minecraft.client.gui.Gui;
import net.minecraft.client.gui.screens.Screen;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/** In 26.x the current screen lives on {@link Gui} (gui.screen() / gui.setScreen()). */
@Mixin(Gui.class)
public abstract class GuiMixin {
	@Inject(method = "setScreen", at = @At("RETURN"))
	private void bazaarbridge$onSetScreen(Screen requested, CallbackInfo ci) {
		BridgeState.onScreen(((Gui) (Object) this).screen());
	}
}
