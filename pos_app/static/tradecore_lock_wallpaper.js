/* Per-user lock-screen image and video wallpaper settings. */
(function () {
  const overlay = document.getElementById("tradecoreIdleLock");
  const modal = document.getElementById("tradecoreLockWallpaperModal");
  const settings = document.getElementById("tradecoreLockWallpaperSettings");
  if (!overlay || !modal || !settings) return;

  const previewImage = document.getElementById("tradecoreLockWallpaperPreview");
  const previewVideo = document.getElementById("tradecoreLockWallpaperPreviewVideo");
  const lockVideo = document.getElementById("tradecoreIdleLockVideo");
  const previewName = document.getElementById("tradecoreLockWallpaperPreviewName");
  const fileInput = document.getElementById("tradecoreLockWallpaperFile");
  const uploadButton = document.getElementById("tradecoreLockWallpaperUpload");
  const removeButton = document.getElementById("tradecoreLockWallpaperRemove");
  const applyButton = document.getElementById("tradecoreLockWallpaperApply");
  const defaultButton = document.getElementById("tradecoreLockWallpaperDefault");
  const status = document.getElementById("tradecoreLockWallpaperStatus");
  const successToast = document.getElementById("tradecoreWallpaperSuccessToast");
  const successToastMessage = document.getElementById("tradecoreWallpaperSuccessToastMessage");
  const timeoutSelect = document.getElementById("tradecoreLockTimeoutSelect");
  const timeoutSaveButton = document.getElementById("tradecoreLockTimeoutSave");
  const timeoutOptions = [5, 10, 15, 30, 60];
  const choices = Array.from(modal.querySelectorAll("[data-wallpaper-preset-choice]"));
  const presets = {
    aurora: { url: overlay.dataset.wallpaperAurora, type: "image" },
    dawn: { url: overlay.dataset.wallpaperDawn, type: "image" },
    forest: { url: overlay.dataset.wallpaperForest, type: "image" },
    "wallpaper-video": { url: overlay.dataset.wallpaperVideo, type: "video" }
  };
  const presetNames = Object.fromEntries(choices.map(button => [button.dataset.wallpaperPresetChoice, button.dataset.wallpaperName]));
  let customUrl = overlay.dataset.wallpaperCustomUrl || "";
  let customType = overlay.dataset.wallpaperCustomType === "video" ? "video" : "image";
  let fallbackPreset = presets[overlay.dataset.wallpaperFallback] ? overlay.dataset.wallpaperFallback : "aurora";
  let pendingPreviewUrl = "";
  let pendingPreviewType = "";
  let activePreset = normalizePreset(overlay.dataset.wallpaperPreset);
  let selectedPreset = activePreset;
  let successToastTimer = null;
  const currentTimeout = Number(overlay.dataset.lockTimeoutMinutes || 5);
  if (timeoutSelect) timeoutSelect.value = String(timeoutOptions.includes(currentTimeout) ? currentTimeout : 5);

  function normalizePreset(value) {
    if (value === "custom" && (customUrl || pendingPreviewUrl)) return "custom";
    return Object.prototype.hasOwnProperty.call(presets, value) ? value : "aurora";
  }

  function wallpaperType(preset) {
    if (preset === "custom") return pendingPreviewUrl ? pendingPreviewType : customType;
    return presets[preset]?.type || "image";
  }

  function wallpaperUrl(preset) {
    return preset === "custom" ? (pendingPreviewUrl || customUrl) : (presets[preset]?.url || presets.aurora.url);
  }

  function checkedUrl(value) {
    const url = new URL(value, window.location.href);
    if (url.origin !== window.location.origin) throw new Error("Wallpaper must be served by this application.");
    return url.href;
  }

  function csrfToken() {
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    try { if (match) return decodeURIComponent(match[1]); }
    catch (error) {}
    const input = document.querySelector("[name=csrfmiddlewaretoken]");
    return input?.value || "";
  }

  function playLockWallpaper() {
    if (!lockVideo || overlay.dataset.wallpaperType !== "video" || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    lockVideo.play().catch(() => {});
  }

  function pauseLockWallpaper() {
    if (lockVideo) lockVideo.pause();
  }

  function setOverlayWallpaper(preset) {
    const normalized = normalizePreset(preset);
    const type = wallpaperType(normalized);
    const url = wallpaperUrl(normalized);
    try {
      const safeUrl = checkedUrl(url);
      overlay.classList.add("has-wallpaper");
      if (type === "video" && lockVideo) {
        overlay.classList.add("uses-wallpaper-video");
        overlay.style.removeProperty("--tradecore-lock-wallpaper");
        if (lockVideo.src !== safeUrl) {
          lockVideo.src = safeUrl;
          lockVideo.load();
        }
      } else {
        overlay.classList.remove("uses-wallpaper-video");
        pauseLockWallpaper();
        const escapedUrl = safeUrl.replace(/["\\\r\n]/g, char => encodeURIComponent(char));
        overlay.style.setProperty("--tradecore-lock-wallpaper", `url("${escapedUrl}")`);
      }
      overlay.dataset.wallpaperPreset = normalized;
      overlay.dataset.wallpaperType = type;
      overlay.dataset.wallpaperCustomUrl = customUrl;
      overlay.dataset.wallpaperCustomType = customType;
      overlay.dataset.wallpaperFallback = fallbackPreset;
      activePreset = normalized;
      if (overlay.classList.contains("is-active")) playLockWallpaper();
      return true;
    } catch (error) {
      overlay.classList.remove("uses-wallpaper-video");
      pauseLockWallpaper();
      overlay.style.removeProperty("--tradecore-lock-wallpaper");
      overlay.classList.remove("has-wallpaper");
      return false;
    }
  }

  function setPreview(preset, previewUrl, play = true) {
    const type = wallpaperType(preset);
    const url = previewUrl || wallpaperUrl(preset);
    if (type === "video" && previewVideo) {
      if (previewImage) previewImage.classList.add("hidden");
      previewVideo.classList.remove("hidden");
      try {
        const safeUrl = checkedUrl(url);
        if (previewVideo.src !== safeUrl) {
          previewVideo.src = safeUrl;
          previewVideo.load();
        }
        if (play) previewVideo.play().catch(() => {});
      } catch (error) {
        previewVideo.pause();
      }
    } else {
      if (previewVideo) {
        previewVideo.pause();
        previewVideo.removeAttribute("src");
        previewVideo.load();
        previewVideo.classList.add("hidden");
      }
      if (previewImage) {
        previewImage.classList.remove("hidden");
        if (url) previewImage.src = url;
      }
    }
  }

  function setSelected(preset, previewUrl, playPreview = true) {
    selectedPreset = normalizePreset(preset);
    setPreview(selectedPreset, previewUrl, playPreview);
    if (previewName) previewName.textContent = selectedPreset === "custom" ? (settings.dataset.customName || "Custom wallpaper") : (presetNames[selectedPreset] || settings.dataset.defaultName || "Aurora Valley");
    choices.forEach(button => {
      const selected = button.dataset.wallpaperPresetChoice === selectedPreset;
      button.setAttribute("aria-pressed", selected ? "true" : "false");
      button.classList.toggle("border-purple-700", selected);
      button.classList.toggle("border-transparent", !selected);
      button.classList.toggle("ring-2", selected);
      button.classList.toggle("ring-purple-100", selected);
    });
    if (applyButton) applyButton.disabled = selectedPreset === "custom" && !customUrl && !pendingPreviewUrl;
    if (removeButton) removeButton.disabled = !customUrl;
  }

  function setStatus(message) {
    if (status) status.textContent = message || "";
  }

  function showSuccess(message) {
    setStatus(message);
    if (!successToast || !successToastMessage) return;
    successToastMessage.textContent = message;
    successToast.classList.remove("hidden");
    if (successToastTimer) window.clearTimeout(successToastTimer);
    successToastTimer = window.setTimeout(() => successToast.classList.add("hidden"), 3200);
  }

  async function saveIdleTimeout() {
    const minutes = Number(timeoutSelect?.value);
    if (!timeoutOptions.includes(minutes) || !timeoutSaveButton) return;
    timeoutSaveButton.disabled = true;
    setStatus(settings.dataset.timeoutSaving || "Saving screen lock time…");
    try {
      const response = await fetch(settings.dataset.uploadUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken(), "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" },
        body: JSON.stringify({ action: "set_timeout", minutes })
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.message || settings.dataset.timeoutFailed || "Could not save screen lock time.");
      overlay.dataset.lockTimeoutMinutes = String(data.minutes);
      window.tradeCoreSetIdleLockTimeout?.(data.minutes);
      try { localStorage.setItem(`tradecore_lock_timeout_${document.body.dataset.tradecoreUser || "session"}`, String(data.minutes)); } catch (error) {}
      showSuccess(`${settings.dataset.timeoutSaved || "Screen lock time saved."} (${data.minutes} min)`);
    } catch (error) {
      setStatus(error.message || settings.dataset.timeoutFailed || "Could not save screen lock time.");
    } finally {
      timeoutSaveButton.disabled = false;
    }
  }

  function clearPendingPreview() {
    if (pendingPreviewUrl) URL.revokeObjectURL(pendingPreviewUrl);
    pendingPreviewUrl = "";
    pendingPreviewType = "";
  }

  function openModal() {
    clearPendingPreview();
    if (fileInput) fileInput.value = "";
    setSelected(activePreset);
    setStatus("");
    modal.classList.remove("hidden");
    modal.classList.add("flex");
    modal.setAttribute("aria-hidden", "false");
  }

  function closeModal() {
    modal.classList.add("hidden");
    modal.classList.remove("flex");
    modal.setAttribute("aria-hidden", "true");
    if (previewVideo) previewVideo.pause();
    clearPendingPreview();
    if (fileInput) fileInput.value = "";
    setSelected(activePreset, undefined, false);
  }

  async function applySelection() {
    const pendingFile = fileInput?.files?.[0];
    if (selectedPreset === "custom" && pendingPreviewUrl && pendingFile) {
      await uploadWallpaper(pendingFile);
      return;
    }
    if (selectedPreset === "custom" && !customUrl) return;
    applyButton.disabled = true;
    setStatus(settings.dataset.applying || "Applying wallpaper…");
    try {
      const response = await fetch(settings.dataset.uploadUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken(), "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" },
        body: JSON.stringify({ action: "select", preset: selectedPreset })
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.message || settings.dataset.uploadFailed || "Could not apply wallpaper.");
      activePreset = normalizePreset(data.active_preset);
      fallbackPreset = presets[data.fallback_preset] ? data.fallback_preset : fallbackPreset;
      if (presets[activePreset]) fallbackPreset = activePreset;
      customUrl = data.custom_url || customUrl;
      customType = data.custom_type === "video" ? "video" : customType;
      const applied = setOverlayWallpaper(activePreset);
      setSelected(activePreset);
      if (!applied) throw new Error(settings.dataset.applyFailed || "The selected wallpaper could not be displayed.");
      showSuccess(settings.dataset.applySuccess || "Wallpaper saved to your account.");
    } catch (error) {
      setStatus(error.message || settings.dataset.uploadFailed || "Could not apply wallpaper.");
    } finally {
      if (applyButton) applyButton.disabled = selectedPreset === "custom" && !customUrl && !pendingPreviewUrl;
    }
  }

  window.tradeCorePlayLockWallpaper = playLockWallpaper;
  window.tradeCorePauseLockWallpaper = pauseLockWallpaper;
  window.tradeCoreOpenLockWallpaperSettings = openModal;
  window.tradeCoreCloseLockWallpaperSettings = closeModal;

  choices.forEach(button => button.addEventListener("click", () => {
    clearPendingPreview();
    if (fileInput) fileInput.value = "";
    setSelected(button.dataset.wallpaperPresetChoice);
    setStatus("");
  }));

  fileInput?.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    clearPendingPreview();
    if (!file) { setSelected(activePreset); return; }
    const isMp4 = file.type === "video/mp4" || /\.mp4$/i.test(file.name);
    if (file.type.startsWith("video/") && !isMp4) {
      setSelected(activePreset);
      setStatus(settings.dataset.videoFormat || "Choose an MP4 video.");
      fileInput.value = "";
      return;
    }
    pendingPreviewType = isMp4 ? "video" : "image";
    pendingPreviewUrl = URL.createObjectURL(file);
    setSelected("custom", pendingPreviewUrl);
    setStatus(settings.dataset.fileReady || "File selected. Click Upload and use wallpaper to save it.");
  });

  async function uploadWallpaper(file) {
    if (!file) return;
    const isMp4 = file.type === "video/mp4" || /\.mp4$/i.test(file.name);
    const maxSize = isMp4 ? 25 * 1024 * 1024 : 8 * 1024 * 1024;
    if (file.size > maxSize) {
      setStatus(isMp4 ? (settings.dataset.videoTooLarge || "MP4 video must be under 25 MB.") : (settings.dataset.imageTooLarge || "Image must be under 8 MB."));
      return;
    }
    uploadButton.disabled = true;
    if (applyButton) applyButton.disabled = true;
    setStatus(settings.dataset.uploading || "Uploading your wallpaper…");
    try {
      const body = new FormData();
      body.append("screensaver", file);
      const response = await fetch(settings.dataset.uploadUrl, {
        method: "POST", credentials: "same-origin",
        headers: { "X-CSRFToken": csrfToken(), "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" },
        body
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.message || settings.dataset.uploadFailed || "Could not save wallpaper.");
      customUrl = data.custom_url || "";
      customType = data.custom_type === "video" ? "video" : "image";
      activePreset = "custom";
      fallbackPreset = presets[data.fallback_preset] ? data.fallback_preset : fallbackPreset;
      overlay.dataset.wallpaperCustomUrl = customUrl;
      overlay.dataset.wallpaperCustomType = customType;
      clearPendingPreview();
      const applied = setOverlayWallpaper("custom");
      if (fileInput) fileInput.value = "";
      setSelected("custom");
      if (!applied) throw new Error(settings.dataset.applyFailed || "The uploaded wallpaper could not be displayed.");
      showSuccess(settings.dataset.uploadSuccess || "Your wallpaper is now active on the lock screen.");
    } catch (error) {
      setStatus(error.message || settings.dataset.uploadFailed || "Could not save wallpaper.");
    } finally {
      uploadButton.disabled = false;
      if (applyButton) applyButton.disabled = selectedPreset === "custom" && !customUrl && !pendingPreviewUrl;
    }
  }

  uploadButton?.addEventListener("click", async () => {
    const file = fileInput?.files?.[0];
    if (!file) {
      setStatus(settings.dataset.noFile || "Choose an image or MP4 video first.");
      fileInput?.focus();
      fileInput?.click();
      return;
    }
    await uploadWallpaper(file);
  });

  removeButton?.addEventListener("click", async () => {
    if (!customUrl) return;
    removeButton.disabled = true;
    setStatus(settings.dataset.removing || "Removing uploaded wallpaper…");
    try {
      const response = await fetch(settings.dataset.uploadUrl, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken(), "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" },
        body: JSON.stringify({ action: "remove" })
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.message || settings.dataset.uploadFailed || "Could not remove wallpaper.");
      customUrl = "";
      customType = "image";
      activePreset = normalizePreset(data.active_preset || fallbackPreset);
      if (presets[activePreset]) fallbackPreset = activePreset;
      overlay.dataset.wallpaperCustomUrl = "";
      overlay.dataset.wallpaperCustomType = "image";
      const applied = setOverlayWallpaper(activePreset);
      setSelected(activePreset);
      if (!applied) throw new Error(settings.dataset.applyFailed || "The fallback wallpaper could not be displayed.");
      showSuccess(settings.dataset.removeSuccess || "Uploaded wallpaper removed.");
    } catch (error) {
      setStatus(error.message || settings.dataset.uploadFailed || "Could not remove wallpaper.");
      removeButton.disabled = !customUrl;
    }
  });

  timeoutSaveButton?.addEventListener("click", saveIdleTimeout);
  applyButton?.addEventListener("click", applySelection);
  defaultButton?.addEventListener("click", () => {
    clearPendingPreview();
    if (fileInput) fileInput.value = "";
    setSelected("aurora");
    applySelection();
  });
  modal.addEventListener("keydown", event => { if (event.key === "Escape") closeModal(); });
  document.getElementById("tradecoreOpenLockWallpaperSettings")?.addEventListener("click", openModal);

  setOverlayWallpaper(activePreset);
})();
