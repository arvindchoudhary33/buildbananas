-- Opens a fresh console that talks an idea through.
local support = require("support")

require("buildbananas").clarify("make it faster")
local transcript = support.buffer("buildbananas://chat/console")
support.chat_status(transcript, "ready")
support.say("opened")
