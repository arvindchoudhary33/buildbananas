from textual.theme import Theme

# Colours from morhetz/gruvbox colors/gruvbox.vim, dark mode with hard contrast.
GRUVBOX_DARK_HARD = Theme(
    name="gruvbox-dark-hard",
    primary="#83a598",
    secondary="#d3869b",
    accent="#fe8019",
    warning="#fabd2f",
    error="#fb4934",
    success="#b8bb26",
    foreground="#ebdbb2",
    background="#1d2021",
    surface="#282828",
    panel="#3c3836",
    dark=True,
    variables={
        "border": "#83a598",
        "border-blurred": "#504945",
        "text-muted": "#a89984",
        "text-normal": "#d5c4a1",
        "block-cursor-foreground": "#ebdbb2",
        "input-selection-background": "#83a59840",
    },
)
