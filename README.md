# GPT Log Exporter

A small Python script that exports conversations from public ChatGPT share links into Markdown logs.

## Usage

```bash
./chatgpt_share_scraper.py https://chatgpt.com/share/...
```

To export only the visible user/assistant conversation:

```bash
./chatgpt_share_scraper.py --scope visible https://chatgpt.com/share/...
```

## Output

Markdown files are saved to `chatgpt_logs/` by default.

`--scope complete` exports tool calls and hidden nodes as well. Tool outputs that are already redacted by the shared ChatGPT page are saved as `The output of this plugin was redacted.`.

## Options

- `-o, --output`: Set the Markdown output path
- `--out-dir`: Set the output directory
- `--scope complete|visible`: Choose what to export
- `--save-json`: Also save the decoded conversation data as JSON
