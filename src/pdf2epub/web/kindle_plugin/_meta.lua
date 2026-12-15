local _ = require("gettext")
return {
    name = "librarysync",
    fullname = _("Library sync wake-up"),
    description = _([[Wakes the sleeping Kindle every few hours so the PDF to EPUB app on your computer can sync the book library, then lets it sleep again. Installed by that app.]]),
}
