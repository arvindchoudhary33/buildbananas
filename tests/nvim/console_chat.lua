-- Opens the console, and sends it a message.
local support = require("support")

require("buildbananas").console()
local transcript = support.buffer("buildbananas://chat/console")
support.chat_status(transcript, "ready")
local input = support.buffer("buildbananas://message/console")
vim.api.nvim_set_current_buf(input)
vim.api.nvim_buf_set_lines(input, 0, -1, false, { "Hello console" })
support.press("<CR>")
support.wait_for("the message to leave the box", function()
  return support.text(input) == ""
end)
support.say("sent")
support.wait_for("it in the transcript", function()
  return support.text(transcript):find("> Hello console", 1, true)
end)
support.say("shown")
