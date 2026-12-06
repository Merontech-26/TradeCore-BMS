/* Per-user lock-screen image and video wallpaper settings. */
(function () {
  const modal = document.getElementById("tradecoreLockWallpaperModal");
  window.tradeCoreOpenLockWallpaperSettings = window.tradeCoreOpenLockWallpaperSettings || function () {
    if (!modal) return;
    modal.classList.remove("hidden");
    modal.classList.add("flex");
    modal.setAttribute("aria-hidden", "false");
  };
  window.tradeCoreCloseLockWallpaperSettings = window.tradeCoreCloseLockWallpaperSettings || function () {
    if (!modal) return;
    modal.classList.add("hidden");
    modal.classList.remove("flex");
    modal.setAttribute("aria-hidden", "true");
  };
  const overlay = document.getElementById("tradecoreIdleLock");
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
  let choices = Array.from(modal.querySelectorAll("[data-wallpaper-preset-choice], [data-wallpaper-custom-id]"));
  const galleryContainer = document.getElementById("tradecoreCustomWallpaperChoices");
  const toastIcon = successToast?.querySelector("[data-wallpaper-toast-icon]");
  const presets = {
    aurora: { url: overlay.dataset.wallpaperAurora, type: "image" },
    dawn: { url: overlay.dataset.wallpaperDawn, type: "image" },
    forest: { url: overlay.dataset.wallpaperForest, type: "image" },
    "wallpaper-video": { url: overlay.dataset.wallpaperVideo, type: "video" }
  };
  const presetNames = Object.fromEntries(choices.map(button => [button.dataset.wallpaperPresetChoice, button.dataset.wallpaperName]));
  let customUrl = overlay.dataset.wallpaperCustomUrl || "";
  let customType = overlay.dataset.wallpaperCustomType === "video" ? "video" : "image";
  let activeCustomId = overlay.dataset.wallpaperCustomId || "";
  let selectedCustomId = activeCustomId;
  let galleryItems = choices.filter(button => button.dataset.wallpaperCustomId).map(button => ({
    id: button.dataset.wallpaperCustomId,
    name: button.dataset.wallpaperName || "Custom wallpaper",
    url: button.dataset.wallpaperUrl || "",
    type: button.dataset.wallpaperType === "video" ? "video" : "image"
  }));
  let fallbackPreset = presets[overlay.dataset.wallpaperFallback] ? overlay.dataset.wallpaperFallback : "aurora";
  let pendingPreviewUrl = "";
  let pendingPreviewType = "";
  let activePreset = normalizePreset(overlay.dataset.wallpaperPreset);
  let selectedPreset = activePreset;
  let successToastTimer = null;
  const currentTimeout = Number(overlay.dataset.lockTimeoutMinutes || 5);
  if (timeoutSelect) timeoutSelect.value = String(timeoutOptions.includes(currentTimeout) ? currentTimeout : 5);

  function normalizePreset(value) {
    if (value === "custom" && (customUrl || pendingPreviewUrl || galleryItems.length)) return "custom";
    return Object.prototype.hasOwnProperty.call(presets, value) ? value : "aurora";
  }

  function selectedCustomItem() {
    return galleryItems.find(item => item.id === selectedCustomId) || null;
  }

  function wallpaperType(preset) {
    if (preset === "custom") return pendingPreviewUrl ? pendingPreviewType : (selectedCustomItem()?.type || customType);
    return presets[preset]?.type || "image";
  }

  function wallpaperUrl(preset) {
    return preset === "custom" ? (pendingPreviewUrl || selectedCustomItem()?.url || customUrl) : (presets[preset]?.url || presets.aurora.url);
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
      overlay.dataset.wallpaperCustomId = selectedCustomId || activeCustomId;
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
    if (preset === "custom" && !pendingPreviewUrl && !galleryItems.some(item => item.id === selectedCustomId)) {
      selectedCustomId = activeCustomId || galleryItems[galleryItems.length - 1]?.id || "";
    }
    selectedPreset = normalizePreset(preset);
    setPreview(selectedPreset, previewUrl, playPreview);
    if (previewName) previewName.textContent = selectedPreset === "custom" ? (selectedCustomItem()?.name || settings.dataset.customName || "Custom wallpaper") : (presetNames[selectedPreset] || settings.dataset.defaultName || "Aurora Valley");
    choices = Array.from(modal.querySelectorAll("[data-wallpaper-preset-choice], [data-wallpaper-custom-id]"));
    choices.forEach(button => {
      const selected = button.dataset.wallpaperCustomId
        ? selectedPreset === "custom" && button.dataset.wallpaperCustomId === selectedCustomId
        : button.dataset.wallpaperPresetChoice === selectedPreset;
      button.setAttribute("aria-pressed", selected ? "true" : "false");
      button.classList.toggle("border-purple-700", selected);
      button.classList.toggle("border-transparent", !selected);
      button.classList.toggle("ring-2", selected);
      button.classList.toggle("ring-purple-100", selected);
    });
    if (applyButton) applyButton.disabled = selectedPreset === "custom" && !wallpaperUrl("custom") && !pendingPreviewUrl;
    if (removeButton) removeButton.disabled = !customUrl && !galleryItems.length;
  }

  function setStatus(message) {
    if (status) status.textContent = message || "";
  }

  function showToast(message, success = true) {
    setStatus(message);
    if (!successToast || !successToastMessage) return;
    successToastMessage.textContent = message;
    successToast.classList.remove("hidden", "border-emerald-200", "border-rose-200");
    successToast.classList.add("flex", success ? "border-emerald-200" : "border-rose-200");
    if (toastIcon) {
      toastIcon.classList.toggle("bg-emerald-600", success);
      toastIcon.classList.toggle("bg-rose-600", !success);
      toastIcon.innerHTML = success
        ? '<svg viewBox="0 0 20 20" class="h-4 w-4" fill="none" aria-hidden="true"><path d="m4 10 4 4 8-8" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>'
        : '<span aria-hidden="true">!</span>';
    }
    if (successToastTimer) window.clearTimeout(successToastTimer);
    successToastTimer = window.setTimeout(() => successToast.classList.add("hidden"), 3200);
  }

  function showSuccess(message) { showToast(message, true); }
  function showFailure(message) { showToast(message, false); }

  function renderGallery(items) {
    if (!galleryContainer) return;
    galleryItems = Array.isArray(items) ? items : [];
    galleryContainer.replaceChildren();
    galleryItems.forEach(item => {
      if (!item?.id || !item?.url) return;
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.wallpaperCustomId = String(item.id);
      button.dataset.wallpaperName = String(item.name || settings.dataset.customName || "Custom wallpaper");
      button.dataset.wallpaperUrl = String(item.url);
      button.dataset.wallpaperType = item.type === "video" ? "video" : "image";
      button.setAttribute("aria-pressed", "false");
      button.className = "overflow-hidden rounded-xl border-2 border-transparent text-left transition hover:border-purple-300";
      if (button.dataset.wallpaperType === "video") {
        const thumbnail = document.createElement("span");
        thumbnail.className = "flex aspect-video w-full items-center justify-center gap-2 bg-gradient-to-br from-sky-900 via-teal-700 to-emerald-500 text-white";
        thumbnail.textContent = "▶ MP4";
        button.appendChild(thumbnail);
      } else {
        const image = document.createElement("img");
        image.src = button.dataset.wallpaperUrl;
        image.alt = "";
        image.className = "aspect-video w-full object-cover";
        button.appendChild(image);
      }
      const label = document.createElement("span");
      label.className = "block truncate px-2 py-2 text-[10px] font-bold text-slate-700 sm:text-xs";
      label.textContent = button.dataset.wallpaperName;
      button.appendChild(label);
      galleryContainer.appendChild(button);
    });
    choices = Array.from(modal.querySelectorAll("[data-wallpaper-preset-choice], [data-wallpaper-custom-id]"));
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
      showFailure(error.message || settings.dataset.timeoutFailed || "Could not save screen lock time.");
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
    selectedCustomId = activeCustomId;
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
    selectedCustomId = activeCustomId;
    setSelected(activePreset, undefined, false);
  }

  async function applySelection() {
    const pendingFile = fileInput?.files?.[0];
    if (selectedPreset === "custom" && pendingPreviewUrl && pendingFile) {
      await uploadWallpaper(pendingFile);
      return;
    }
    if (selectedPreset === "custom" && !wallpaperUrl("custom")) return;
    applyButton.disabled = true;
    setStatus(settings.dataset.applying || "Applying wallpaper…");
    try {
      const response = await fetch(settings.dataset.uploadUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken(), "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" },
        body: JSON.stringify(selectedPreset === "custom"
          ? { action: "select_custom", wallpaper_id: selectedCustomId }
          : { action: "select", preset: selectedPreset })
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.message || settings.dataset.uploadFailed || "Could not apply wallpaper.");
      activePreset = normalizePreset(data.active_preset);
      fallbackPreset = presets[data.fallback_preset] ? data.fallback_preset : fallbackPreset;
      if (presets[activePreset]) fallbackPreset = activePreset;
      customUrl = data.custom_url || customUrl;
      customType = data.custom_type === "video" ? "video" : customType;
      activeCustomId = data.custom_id || activeCustomId;
      selectedCustomId = activeCustomId;
      if (Array.isArray(data.gallery)) renderGallery(data.gallery);
      overlay.dataset.wallpaperCustomId = activeCustomId;
      const applied = setOverlayWallpaper(activePreset);
      setSelected(activePreset);
      if (!applied) throw new Error(settings.dataset.applyFailed || "The selected wallpaper could not be displayed.");
      showSuccess(settings.dataset.applySuccess || "Wallpaper saved to your account.");
    } catch (error) {
      showFailure(error.message || settings.dataset.uploadFailed || "Could not apply wallpaper.");
    } finally {
      if (applyButton) applyButton.disabled = selectedPreset === "custom" && !wallpaperUrl("custom") && !pendingPreviewUrl;
    }
  }

  window.tradeCorePlayLockWallpaper = playLockWallpaper;
  window.tradeCorePauseLockWallpaper = pauseLockWallpaper;
  window.tradeCoreOpenLockWallpaperSettings = openModal;
  window.tradeCoreCloseLockWallpaperSettings = closeModal;

  modal.addEventListener("click", event => {
    const button = event.target.closest("[data-wallpaper-preset-choice], [data-wallpaper-custom-id]");
    if (!button || !modal.contains(button)) return;
    clearPendingPreview();
    if (fileInput) fileInput.value = "";
    if (button.dataset.wallpaperCustomId) {
      selectedCustomId = button.dataset.wallpaperCustomId;
      const item = selectedCustomItem();
      customType = item?.type || customType;
      customUrl = item?.url || customUrl;
      setSelected("custom", item?.url);
    } else {
      setSelected(button.dataset.wallpaperPresetChoice);
    }
    setStatus("");
  });

  fileInput?.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    clearPendingPreview();
    if (!file) { setSelected(activePreset); return; }
    const isMp4 = file.type === "video/mp4" || /\.mp4$/i.test(file.name);
    if (file.type.startsWith("video/") && !isMp4) {
      setSelected(activePreset);
      showFailure(settings.dataset.videoFormat || "Choose an MP4 video.");
      fileInput.value = "";
      return;
    }
    pendingPreviewType = isMp4 ? "video" : "image";
    pendingPreviewUrl = URL.createObjectURL(file);
    selectedCustomId = "";
    setSelected("custom", pendingPreviewUrl);
    setStatus(settings.dataset.fileReady || "File selected. Click Upload and use wallpaper to save it.");
  });

  async function uploadWallpaper(file) {
    if (!file) return;
    const isMp4 = file.type === "video/mp4" || /\.mp4$/i.test(file.name);
    const maxSize = isMp4 ? 25 * 1024 * 1024 : 8 * 1024 * 1024;
    if (file.size > maxSize) {
      showFailure(isMp4 ? (settings.dataset.videoTooLarge || "MP4 video must be under 25 MB.") : (settings.dataset.imageTooLarge || "Image must be under 8 MB."));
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
      activeCustomId = data.custom_id || "";
      selectedCustomId = activeCustomId;
      if (Array.isArray(data.gallery)) renderGallery(data.gallery);
      fallbackPreset = presets[data.fallback_preset] ? data.fallback_preset : fallbackPreset;
      overlay.dataset.wallpaperCustomUrl = customUrl;
      overlay.dataset.wallpaperCustomType = customType;
      overlay.dataset.wallpaperCustomId = activeCustomId;
      clearPendingPreview();
      const applied = setOverlayWallpaper("custom");
      if (fileInput) fileInput.value = "";
      setSelected("custom");
      if (!applied) throw new Error(settings.dataset.applyFailed || "The uploaded wallpaper could not be displayed.");
      showSuccess(settings.dataset.uploadSuccess || "Your wallpaper is now active on the lock screen.");
    } catch (error) {
      showFailure(error.message || settings.dataset.uploadFailed || "Could not save wallpaper.");
    } finally {
      uploadButton.disabled = false;
      if (applyButton) applyButton.disabled = selectedPreset === "custom" && !wallpaperUrl("custom") && !pendingPreviewUrl;
    }
  }

  uploadButton?.addEventListener("click", async () => {
    const file = fileInput?.files?.[0];
    if (!file) {
      showFailure(settings.dataset.noFile || "Choose an image or MP4 video first.");
      fileInput?.focus();
      fileInput?.click();
      return;
    }
    await uploadWallpaper(file);
  });

  removeButton?.addEventListener("click", async () => {
    if (!customUrl && !galleryItems.length) return;
    removeButton.disabled = true;
    setStatus(settings.dataset.removing || "Removing uploaded wallpaper…");
    try {
      const response = await fetch(settings.dataset.uploadUrl, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken(), "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" },
        body: JSON.stringify({ action: "remove", wallpaper_id: selectedCustomId })
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.message || settings.dataset.uploadFailed || "Could not remove wallpaper.");
      customUrl = data.custom_url || "";
      customType = data.custom_type === "video" ? "video" : "image";
      activeCustomId = data.custom_id || "";
      selectedCustomId = activeCustomId;
      if (Array.isArray(data.gallery)) renderGallery(data.gallery);
      activePreset = normalizePreset(data.active_preset || fallbackPreset);
      if (presets[activePreset]) fallbackPreset = activePreset;
      overlay.dataset.wallpaperCustomUrl = customUrl;
      overlay.dataset.wallpaperCustomType = customType;
      overlay.dataset.wallpaperCustomId = activeCustomId;
      const applied = setOverlayWallpaper(activePreset);
      setSelected(activePreset);
      if (!applied) throw new Error(settings.dataset.applyFailed || "The fallback wallpaper could not be displayed.");
      showSuccess(settings.dataset.removeSuccess || "Uploaded wallpaper removed.");
    } catch (error) {
      showFailure(error.message || settings.dataset.uploadFailed || "Could not remove wallpaper.");
      removeButton.disabled = !customUrl && !galleryItems.length;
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

  if (activePreset === "custom") setSelected("custom", undefined, false);
  else setSelected(activePreset, undefined, false);
  setOverlayWallpaper(activePreset);
})();
