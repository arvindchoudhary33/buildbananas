-- A task whose stage has no chat opens the console, with a message about the task started.
local support = require("support")

support.pick("PRE-4")
local transcript = support.buffer("buildbananas://chat/PRE-4")
support.chat_status(transcript, "ready")
local input = support.buffer("buildbananas://message/PRE-4")
support.wait_for("the message about the task", function()
  return support.text(input) == "About PRE-4: "
end)
support.say("prefilled")
