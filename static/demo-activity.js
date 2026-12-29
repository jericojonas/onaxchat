(() => {
    const imageHelp = document.getElementById("image-help");
    if (imageHelp) imageHelp.textContent = "Lampiran dinonaktifkan di demo publik.";

    for (const id of ["attach-image", "image"]) {
        const control = document.getElementById(id);
        if (control) control.disabled = true;
    }

    let lastActivity = 0;
    const reportActivity = () => {
        const now = Date.now();
        if (now - lastActivity < 60000) return;
        lastActivity = now;
        navigator.sendBeacon("/__demo/activity", new Blob());
    };
    for (const eventName of ["pointerdown", "keydown", "touchstart"]) {
        window.addEventListener(eventName, reportActivity, {passive: true});
    }
})();
