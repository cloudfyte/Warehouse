"""One printable page of barcodes for the billing counter.

Tags already attached to garments cannot be reprinted, but a barcode the
scanner *can* read does not have to be on the garment. This draws the same
codes at the corrected geometry onto an A4 sheet that lives beside the till:
the cashier reads the number printed under the bars on the garment's own tag,
finds that number on the sheet, and scans the sheet instead.

Matching a number to a number is what makes it safe — the code carries the
disguised price, so scanning the wrong row would charge the wrong amount.
"""
from django.core.management.base import BaseCommand
from django.utils.html import escape

from warehouse.models import FinishedProduct, ProductSet
from warehouse.services.barcode import generate_barcode_svg

PAGE = """<!doctype html>
<meta charset="utf-8"><title>Counter Barcode Sheet</title>
<style>
  @page {{ size: A4; margin: 8mm; }}
  body {{ font: 11px/1.3 system-ui, sans-serif; margin: 0; }}
  h1 {{ font-size: 15px; margin: 0 0 2mm; }}
  p.how {{ font-size: 10px; margin: 0 0 4mm; color: #444; }}
  .grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 3mm; }}
  .cell {{ border: 1px solid #bbb; padding: 2mm; break-inside: avoid; text-align: center; }}
  .name {{ font-weight: 700; font-size: 10px; height: 2.4em; overflow: hidden; }}
  .meta {{ font-size: 9px; color: #666; }}
  .code {{ font: 700 13px ui-monospace, monospace; letter-spacing: .5px; }}
  svg {{ display: block; margin: 1mm auto 0; }}
</style>
<h1>Counter barcode sheet — old tags</h1>
<p class="how">The tags on these garments were printed before the barcode fix and many
scanners cannot read them. Read the number printed under the bars on the garment's tag,
find the <b>same number</b> here, and scan this sheet instead. Match the number, not the
name — the code carries the price.</p>
<div class="grid">{cells}</div>
"""


class Command(BaseCommand):
    help = "Render a printable A4 sheet of barcodes for the billing counter."

    def add_arguments(self, parser):
        parser.add_argument("--before", help="ISO datetime; include rows created before it.")
        parser.add_argument("--codes", help="Comma-separated barcodes instead of --before.")
        parser.add_argument("--out", required=True, help="Where to write the HTML.")

    def handle(self, *args, **opts):
        if not opts["before"] and not opts["codes"]:
            self.stderr.write("Pass --before or --codes.")
            return
        wanted = [c.strip() for c in (opts["codes"] or "").split(",") if c.strip()]

        rows = []
        for model in (FinishedProduct, ProductSet):
            qs = model.objects.all()
            qs = qs.filter(barcode__in=wanted) if wanted else qs.filter(created_at__lt=opts["before"])
            for r in qs.order_by("barcode"):
                rows.append((r.barcode,
                             (getattr(r, "name", "") or "").strip() or "—",
                             (getattr(r, "size", "") or "").strip()))

        cells = []
        for code, name, size in rows:
            # The stored image may predate the fix; redraw so the sheet is always correct.
            cells.append(
                f'<div class="cell"><div class="name">{escape(name)}</div>'
                f'<div class="meta">{escape(size) or "&nbsp;"}</div>'
                f'<div class="code">{escape(code)}</div>'
                f'{generate_barcode_svg(code)}</div>')

        with open(opts["out"], "w") as fh:
            fh.write(PAGE.format(cells="".join(cells)))
        self.stdout.write(f"{len(rows)} barcodes -> {opts['out']}")
