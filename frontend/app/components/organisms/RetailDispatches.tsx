"use client";
import { useMemo, useState } from "react";
import { Truck, ScanLine, Package, Send, X, AlertTriangle, Link2, RefreshCw, Scale, Undo2, Tag, ChevronRight } from "lucide-react";
import type { FinishedProduct, ShopCategory, WarehouseLocation } from "@/app/types";
import { formatMoney, productName } from "@/app/lib/formatters";
import { friendlyError } from "@/app/lib/errors";
import { showToast } from "@/app/lib/toast";
import Input from "@/app/components/atoms/Input";
import Select from "@/app/components/atoms/Select";
import Button from "@/app/components/atoms/Button";
import Modal from "@/app/components/atoms/Modal";
import BarcodeScanner from "@/app/components/atoms/BarcodeScanner";
import Field from "@/app/components/molecules/Field";
import PageHeader from "@/app/components/molecules/PageHeader";
import ErrorBanner from "@/app/components/molecules/ErrorBanner";
import ShopListing, { draftFrom, type ShopListingDraft } from "@/app/components/molecules/ShopListing";

interface Store { id: string; buildingId: number; name: string; active: boolean }
interface Channel { subsiteId: number; subsiteName: string; apiUrl: string; active: boolean }
interface DispatchItem {
  id: string; quantity: number; packedQuantity: number; unitCost: number;
  finishedProduct: FinishedProduct;
}
interface Hand { id: string; username: string }

interface Dispatch {
  id: string; dispatchNumber: string; status: string; receiptId?: number | null;
  lastError?: string; attempts: number; dispatchDate?: string | null; notes?: string;
  transporterName?: string; lrNumber?: string; vehicleNumber?: string;
  /** Three hands, often: one writes it, one closes the carton, one sends it. */
  packedAt?: string | null; sentAt?: string | null; acknowledgedAt?: string | null;
  createdBy?: Hand | null; packedBy?: Hand | null; sentBy?: Hand | null;
  store: Store; fromWarehouse: WarehouseLocation; items: DispatchItem[];
}

interface CatalogueEntry {
  productId: number; variantId?: number | null; label: string; barcode?: string;
}

interface ReconRow {
  finishedProduct: FinishedProduct; sent: number; returned: number;
  netSent: number; shopHas: number | null; difference: number | null;
}

interface Props {
  channel?: Channel | null;
  stores: Store[];
  dispatches: Dispatch[];
  products: FinishedProduct[];
  unlinked: FinishedProduct[];
  warehouses: WarehouseLocation[];
  canManage: boolean;
  onRefresh?: () => void;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  onMutate: (q: string, v: Record<string, unknown>) => Promise<any>;
}

const STATUS_COLOR: Record<string, string> = {
  DRAFT: "#64748b", PACKED: "#0ea5e9", SENT: "#f59e0b",
  ACKNOWLEDGED: "#10b981", FAILED: "#ef4444", CANCELLED: "#94a3b8",
};
const STATUS_LABEL: Record<string, string> = {
  DRAFT: "Being packed", PACKED: "Packed — ready to send", SENT: "Sent",
  ACKNOWLEDGED: "Received by shop", FAILED: "Failed — needs a look", CANCELLED: "Cancelled",
};

const DISPATCH_FIELDS =
  "id dispatchNumber status receiptId lastError attempts dispatchDate notes "
  + "transporterName lrNumber vehicleNumber "
  + "store{id buildingId name active} fromWarehouse{id name code} "
  + "items{id quantity packedQuantity unitCost "
  + "finishedProduct{id name sku barcode size quantity costPrice salePrice itemType{id name} clothColor{id name}}}";

/**
 * Consignments from this godown to the retail shop.
 *
 * Not sales. Moving goods to your own shop books no revenue and no debtor —
 * it is the same stock in a different building. What matters here is counting
 * once: the carton is scanned shut, stock leaves at that moment, and the shop
 * is told exactly once.
 */
function when(iso?: string | null): string {
  if (!iso) return "";
  return new Date(iso).toLocaleString("en-IN",
    { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

export default function RetailDispatches({
  channel, stores, dispatches, products, unlinked, warehouses, canManage, onRefresh, onMutate,
}: Props) {
  const [showNew, setShowNew] = useState(false);
  const [open, setOpen] = useState<Dispatch | null>(null);
  const [scanning, setScanning] = useState(false);
  const [manualCode, setManualCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [linking, setLinking] = useState<FinishedProduct | null>(null);
  const [recon, setRecon] = useState<{ storeId: string; rows: ReconRow[] } | null>(null);
  const [reconStore, setReconStore] = useState("");
  const [returning, setReturning] = useState(false);
  const [ret, setRet] = useState({ storeId: "", reason: "UNSOLD", restock: true });
  const [retLines, setRetLines] = useState<{ productId: string; quantity: string }[]>([]);
  // Their catalogue, fetched when somebody opens the picker. Asking a person to
  // copy numeric ids off another screen is how the wrong garment gets linked.
  // The shop's categories, read once when first needed: its staff add them too,
  // so a copy kept here would go stale and file garments under nothing.
  const [shopCats, setShopCats] = useState<ShopCategory[] | null>(null);
  const [filing, setFiling] = useState<{ product: FinishedProduct; draft: ShopListingDraft } | null>(null);
  const [showUnlinked, setShowUnlinked] = useState(false);
  const [catalogue, setCatalogue] = useState<CatalogueEntry[] | null>(null);
  const [catalogueSearch, setCatalogueSearch] = useState("");
  const [catalogueBusy, setCatalogueBusy] = useState(false);

  // New consignment form
  const [storeId, setStoreId] = useState("");
  const [warehouseId, setWarehouseId] = useState(warehouses[0]?.id ?? "");
  const [lines, setLines] = useState<{ productId: string; quantity: string }[]>([]);
  const [lr, setLr] = useState({ transporterName: "", lrNumber: "", vehicleNumber: "", driverPhone: "" });

  const live = useMemo(
    () => (open ? dispatches.find(d => d.id === open.id) ?? open : null),
    [dispatches, open],
  );

  const configured = !!channel?.active && stores.some(s => s.active);

  async function run<T>(fn: () => Promise<T>, done?: string): Promise<T | undefined> {
    setBusy(true); setErr("");
    try {
      const out = await fn();
      if (done) showToast(done, "success");
      onRefresh?.();
      return out;
    } catch (e: unknown) {
      const msg = friendlyError(e);
      setErr(msg); showToast(msg, "error");
    } finally { setBusy(false); }
  }

  async function loadShopCats(): Promise<ShopCategory[]> {
    if (shopCats) return shopCats;
    const data = await onMutate("query { shopCategories { id name } }", {});
    const got: ShopCategory[] = data?.shopCategories ?? [];
    setShopCats(got);
    return got;
  }

  async function openFiling(product: FinishedProduct) {
    setErr("");
    try {
      await loadShopCats();
      setFiling({ product, draft: draftFrom(product) });
    } catch (e) {
      setErr(friendlyError(e));
    }
  }

  async function saveFiling() {
    if (!filing) return;
    const { product, draft } = filing;
    if (!draft.categoryId) { setErr("Pick a category — the shop cannot list it without one."); return; }
    await run(async () => {
      await onMutate(
        `mutation S($id:ID!,$cat:Int,$catName:String,$desc:String,$hsn:String,$gst:Float,$ch:String){
           setShopListing(finishedProductId:$id,categoryId:$cat,categoryName:$catName,
             description:$desc,hsnCode:$hsn,gstPercentage:$gst,channel:$ch){
             finishedProduct{id shopCategoryId shopCategoryName shopChannel}}}`,
        {
          id: product.id,
          cat: Number(draft.categoryId),
          catName: draft.categoryName,
          desc: draft.description,
          hsn: draft.hsnCode,
          gst: draft.gstPercentage === "" ? null : Number(draft.gstPercentage),
          ch: draft.channel,
        },
      );
      setFiling(null);
      onRefresh?.();
    }, "Filed for the shop");
  }

  async function createDispatch() {
    const payload = lines
      .filter(l => l.productId && parseInt(l.quantity, 10) > 0)
      .map(l => ({ finishedProductId: l.productId, quantity: parseInt(l.quantity, 10) }));
    if (!storeId) { setErr("Which shop is this going to?"); return; }
    if (!payload.length) { setErr("Add at least one product."); return; }

    const res = await run(() => onMutate(
      `mutation C($s:ID!,$w:ID!,$l:[DispatchLineInput!]!,$t:String,$lr:String,$v:String,$d:String){`
      + `createRetailDispatch(storeId:$s,warehouseId:$w,lines:$l,transporterName:$t,lrNumber:$lr,vehicleNumber:$v,driverPhone:$d)`
      + `{dispatch{${DISPATCH_FIELDS}}}}`,
      {
        s: storeId, w: warehouseId, l: payload,
        t: lr.transporterName || undefined, lr: lr.lrNumber || undefined,
        v: lr.vehicleNumber || undefined, d: lr.driverPhone || undefined,
      },
    ), "Consignment opened. Scan the garments into the carton.");
    const made = res?.createRetailDispatch?.dispatch;
    if (made) {
      setShowNew(false); setLines([]); setLr({ transporterName: "", lrNumber: "", vehicleNumber: "", driverPhone: "" });
      setOpen(made);
    }
  }

  async function scan(code: string) {
    if (!live || !code.trim()) return;
    const res = await run(() => onMutate(
      `mutation S($id:ID!,$b:String!){scanIntoRetailDispatch(id:$id,barcode:$b)`
      + `{item{id packedQuantity quantity finishedProduct{id sku}}}}`,
      { id: live.id, b: code.trim() },
    ));
    const item = res?.scanIntoRetailDispatch?.item;
    if (item) {
      showToast(`${item.finishedProduct.sku} — ${item.packedQuantity} of ${item.quantity} packed.`, "success");
      setManualCode("");
    }
  }

  async function pack(allowShort: boolean) {
    if (!live) return;
    await run(() => onMutate(
      `mutation P($id:ID!,$short:Boolean){packRetailDispatch(id:$id,allowShort:$short){dispatch{${DISPATCH_FIELDS}}}}`,
      { id: live.id, short: allowShort },
    ), "Cartons closed. The stock has left the godown.");
  }

  async function send() {
    if (!live) return;
    await run(() => onMutate(
      `mutation S($id:ID!){sendRetailDispatch(id:$id){dispatch{${DISPATCH_FIELDS}}}}`,
      { id: live.id },
    ), "The shop has been told.");
  }

  async function cancel() {
    if (!live) return;
    await run(() => onMutate(
      `mutation C($id:ID!){cancelRetailDispatch(id:$id){dispatch{${DISPATCH_FIELDS}}}}`,
      { id: live.id },
    ), "Consignment cancelled. Stock is back in the godown.");
  }

  /** The shop's store list, fetched rather than typed. */
  async function pullStores() {
    const res = await run(() => onMutate(
      `mutation P{pullRetailStores{stores{id buildingId name active}}}`, {},
    ));
    const found = res?.pullRetailStores?.stores?.filter((s: Store) => s.active).length ?? 0;
    if (found) showToast(`${found} store${found === 1 ? "" : "s"} found at the shop.`, "success");
  }

  /** What we sent, against what the shop says it has. */
  async function loadRecon(storeId: string) {
    if (!storeId) return;
    const res = await run(() => onMutate(
      `query R($s:ID!){retailReconciliation(storeId:$s){sent returned netSent shopHas difference `
      + `finishedProduct{id name sku size itemType{id name}}}}`,
      { s: storeId },
    ));
    if (res?.retailReconciliation) setRecon({ storeId, rows: res.retailReconciliation });
  }

  async function saveReturn() {
    const payload = retLines
      .filter(l => l.productId && parseInt(l.quantity, 10) > 0)
      .map(l => ({ finishedProductId: l.productId, quantity: parseInt(l.quantity, 10) }));
    if (!ret.storeId) { setErr("Which shop did it come back from?"); return; }
    if (!payload.length) { setErr("What came back?"); return; }

    await run(() => onMutate(
      `mutation R($s:ID!,$w:ID!,$l:[ReturnLineInput!]!,$reason:String,$restock:Boolean){`
      + `createRetailReturn(storeId:$s,warehouseId:$w,lines:$l,reason:$reason,restock:$restock)`
      + `{retailReturn{id returnNumber}}}`,
      { s: ret.storeId, w: warehouseId, l: payload, reason: ret.reason, restock: ret.restock },
    ), ret.restock ? "Goods are back in the godown." : "Return recorded. Not put back into sellable stock.");
    setReturning(false); setRetLines([]);
  }

  async function loadCatalogue(term = "") {
    setCatalogueBusy(true);
    try {
      const res = await onMutate(
        `query C($s:String){retailCatalogue(search:$s,limit:400){productId variantId label barcode}}`,
        { s: term || undefined });
      setCatalogue(res?.retailCatalogue ?? []);
    } catch (e: unknown) {
      setErr(friendlyError(e));
      setCatalogue([]);
    } finally {
      setCatalogueBusy(false);
    }
  }

  function openLink(product: FinishedProduct) {
    setLinking(product);
    setCatalogue(null);
    setCatalogueSearch("");
    setErr("");
    loadCatalogue("");
  }

  async function linkTo(entry: CatalogueEntry) {
    if (!linking) return;
    await run(() => onMutate(
      `mutation L($fp:ID!,$p:Int!,$v:Int){linkRetailProduct(finishedProductId:$fp,productId:$p,variantId:$v){link{id productId variantId}}}`,
      { fp: linking.id, p: entry.productId, v: entry.variantId ?? undefined },
    ), `${productName(linking)} linked to ${entry.label}.`);
    setLinking(null);
  }

  const packedAll = !!live?.items.every(i => i.packedQuantity >= i.quantity);
  const packedSome = !!live?.items.some(i => i.packedQuantity > 0);

  return (
    <div style={{ padding: 24 }}>
      <PageHeader
        title="To the Shop"
        sub={channel
          ? `Consignments to ${channel.subsiteName}`
          : "No shop connected yet"}
        actions={canManage && configured ? (
          <>
            <Button variant="ghost" onClick={pullStores} disabled={busy} title="Re-read the shop's store list">
              <RefreshCw size={14} /> Sync stores
            </Button>
            <Button variant="ghost" onClick={() => { setReturning(true); setErr(""); setRetLines([{ productId: "", quantity: "" }]); }}>
              <Undo2 size={14} /> Goods Back
            </Button>
            <Button variant="primary" onClick={() => { setShowNew(true); setErr(""); setLines([{ productId: "", quantity: "" }]); }}>
              <Truck size={14} /> New Consignment
            </Button>
          </>
        ) : undefined}
      />

      {!configured && (
        <div style={{
          display: "flex", gap: 10, alignItems: "flex-start", padding: "12px 14px",
          borderRadius: 10, background: "#f59e0b18", border: "1px solid #f59e0b55",
          fontSize: 13, lineHeight: 1.6, marginBottom: 16,
        }}>
          <AlertTriangle size={16} style={{ flex: "none", marginTop: 2, color: "#b45309" }} />
          <div>
            <strong>Not connected to the shop yet.</strong>{" "}
            {!channel?.active
              ? "Set the retail subsite under Settings — its id, its address, and a service login of its own."
              : "The subsite is set. Fetch its stores and nothing has to be typed."}
            {channel?.active && canManage && (
              <div style={{ marginTop: 8 }}>
                <Button variant="secondary" onClick={pullStores} disabled={busy}>
                  <RefreshCw size={13} /> Fetch the shop&apos;s stores
                </Button>
              </div>
            )}
          </div>
        </div>
      )}

      {/* Closed by default. Sending settles these by itself, so the list is a
          reference, not a task — and leaving it open made the rare job of
          linking one by hand look like the main one. */}
      {unlinked.length > 0 && (
        <div style={{
          borderRadius: 10, border: "1px solid var(--line)", padding: "10px 14px", marginBottom: 16,
        }}>
          <button type="button" onClick={() => setShowUnlinked(v => !v)}
            style={{
              display: "flex", alignItems: "center", gap: 8, width: "100%", padding: 0,
              border: "none", background: "transparent", color: "var(--ink)",
              fontSize: 13, cursor: "pointer", textAlign: "left",
            }}>
            <ChevronRight size={14}
              style={{
                color: "var(--muted)", flexShrink: 0,
                transform: showUnlinked ? "rotate(90deg)" : "none",
                transition: "transform .15s",
              }} />
            <span>
              <strong>{unlinked.length}</strong> not on the shop&apos;s list yet
              <span style={{ color: "var(--muted)" }}> — they are created when you send them.</span>
            </span>
          </button>
          {showUnlinked && (
            <div style={{ marginTop: 10 }}>
              <div style={{ fontSize: 12, color: "var(--muted)", marginBottom: 8, lineHeight: 1.55 }}>
                Only open this if the shop already holds one under a code of its own — pick it
                here and the two become one thing, instead of a second row over there.
              </div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                {unlinked.slice(0, 12).map(p => (
                  <button key={p.id} type="button" disabled={!canManage}
                    onClick={() => openLink(p)}
                    style={{
                      display: "inline-flex", alignItems: "center", gap: 6, padding: "5px 10px",
                      borderRadius: 7, border: "1px solid var(--line)", background: "transparent",
                      color: "var(--ink)", fontSize: 12, cursor: canManage ? "pointer" : "default",
                    }}>
                    <Link2 size={12} /> {productName(p)}{p.size ? ` · ${p.size}` : ""}
                  </button>
                ))}
                {unlinked.length > 12 && (
                  <span style={{ fontSize: 12, color: "var(--muted)", alignSelf: "center" }}>
                    +{unlinked.length - 12} more
                  </span>
                )}
              </div>
            </div>
          )}
        </div>
      )}

      {configured && (
        <div style={{ border: "1px solid var(--line)", borderRadius: 12, padding: "12px 14px", marginBottom: 16 }}>
          <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
            <Scale size={15} style={{ color: "var(--muted)" }} />
            <span style={{ fontSize: 13, fontWeight: 700 }}>Check against the shop</span>
            <Select value={reconStore} onChange={e => { setReconStore(e.target.value); loadRecon(e.target.value); }}
              style={{ width: 200 }}>
              <option value="">Pick a shop…</option>
              {stores.filter(s => s.active).map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
            </Select>
            {reconStore && (
              <Button variant="secondary" onClick={() => loadRecon(reconStore)} disabled={busy}>
                <RefreshCw size={13} /> Re-check
              </Button>
            )}
          </div>

          {recon && (
            recon.rows.length === 0 ? (
              <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 10 }}>
                Nothing has landed at this shop yet.
              </div>
            ) : (
              <>
                <div style={{ fontSize: 11, color: "var(--muted)", margin: "10px 0", lineHeight: 1.55 }}>
                  A difference is not an accusation — sales, their own goods-in from elsewhere, and
                  returns still in a van all show up here. It is the list of rows worth asking about.
                </div>
                <div style={{ border: "1px solid var(--line)", borderRadius: 9, overflow: "hidden" }}>
                  <div style={{
                    display: "grid", gridTemplateColumns: "1fr 70px 70px 80px 80px", gap: 8,
                    padding: "7px 12px", background: "var(--canvas)", fontSize: 11, fontWeight: 700,
                    color: "var(--muted)", textTransform: "uppercase", letterSpacing: 0.4,
                  }}>
                    <span>Product</span><span>Sent</span><span>Back</span><span>Shop has</span><span>Diff</span>
                  </div>
                  <div style={{ maxHeight: 280, overflowY: "auto" }}>
                    {recon.rows.map(r => (
                      <div key={r.finishedProduct.id} style={{
                        display: "grid", gridTemplateColumns: "1fr 70px 70px 80px 80px", gap: 8,
                        padding: "7px 12px", alignItems: "center", borderTop: "1px solid var(--line)", fontSize: 13,
                      }}>
                        <span>{productName(r.finishedProduct)}{r.finishedProduct.size ? ` · ${r.finishedProduct.size}` : ""}</span>
                        <span>{r.sent}</span>
                        <span>{r.returned || "—"}</span>
                        <span>{r.shopHas === null ? "—" : r.shopHas}</span>
                        <span style={{
                          fontWeight: 700,
                          color: r.difference === null ? "var(--muted)"
                            : r.difference === 0 ? "#10b981" : "#b45309",
                        }}>
                          {r.difference === null ? "not tracked" : r.difference > 0 ? `+${r.difference}` : r.difference}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              </>
            )
          )}
        </div>
      )}

      <div style={{ border: "1px solid var(--line)", borderRadius: 12, overflow: "hidden" }}>
        {dispatches.length === 0 ? (
          <div style={{ padding: "40px 20px", textAlign: "center", color: "var(--muted)", fontSize: 13 }}>
            Nothing has gone to the shop yet.
          </div>
        ) : dispatches.map(d => (
          <button key={d.id} type="button" onClick={() => { setOpen(d); setErr(""); }}
            style={{
              display: "flex", width: "100%", alignItems: "center", gap: 12, padding: "12px 14px",
              borderBottom: "1px solid var(--line)", background: "transparent",
              border: "none", borderBottomStyle: "solid", textAlign: "left", cursor: "pointer",
            }}>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ fontWeight: 600, fontSize: 13 }}>
                {d.dispatchNumber} → {d.store.name}
              </div>
              <div style={{ fontSize: 12.5, color: "var(--muted)" }}>
                {d.items.length} line{d.items.length === 1 ? "" : "s"}
                {" · "}{d.items.reduce((n, i) => n + i.quantity, 0)} pcs
                {d.lrNumber ? ` · LR ${d.lrNumber}` : ""}
                {d.receiptId ? ` · their receipt #${d.receiptId}` : ""}
              </div>
              {/* Whose hands it passed through, in the order they touched it. */}
              <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 3 }}>
                {[
                  d.createdBy?.username ? `written by ${d.createdBy.username}` : "",
                  d.packedBy?.username ? `packed by ${d.packedBy.username}` : "",
                  d.sentBy?.username
                    ? `sent by ${d.sentBy.username}${d.sentAt ? ` on ${when(d.sentAt)}` : ""}`
                    : "",
                ].filter(Boolean).join(" · ")}
              </div>
            </div>
            <span style={{
              padding: "3px 10px", borderRadius: 99, fontSize: 12, fontWeight: 600,
              background: (STATUS_COLOR[d.status] || "#888") + "22",
              color: STATUS_COLOR[d.status] || "#888", whiteSpace: "nowrap",
            }}>
              {STATUS_LABEL[d.status] || d.status}
            </span>
          </button>
        ))}
      </div>

      {/* ── new consignment ── */}
      {showNew && (
        <Modal title="New Consignment" subtitle="A packing list. Nothing moves until the cartons are scanned shut."
          width={640} onClose={() => setShowNew(false)} onSubmit={createDispatch}
          footer={
            <div style={{ display: "flex", gap: 10 }}>
              <Button variant="primary" type="submit" disabled={busy} style={{ flex: 1 }}>
                {busy ? "Opening…" : "Open consignment"}
              </Button>
              <Button variant="secondary" onClick={() => setShowNew(false)}>Cancel</Button>
            </div>
          }>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
            <Field label="Shop *">
              <Select value={storeId} onChange={e => setStoreId(e.target.value)}>
                <option value="">Select…</option>
                {stores.filter(s => s.active).map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
              </Select>
            </Field>
            <Field label="From warehouse *">
              <Select value={warehouseId} onChange={e => setWarehouseId(e.target.value)}>
                {warehouses.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
              </Select>
            </Field>
          </div>

          <div style={{ fontSize: 12, fontWeight: 700, color: "var(--muted)", margin: "12px 0 6px", textTransform: "uppercase", letterSpacing: 0.5 }}>
            Products
          </div>
          {lines.map((line, i) => {
            const picked = products.find(p => p.id === line.productId);
            const filed = Boolean(picked?.shopCategoryId);
            return (
            <div key={i} style={{ marginBottom: 8 }}>
            <div style={{ display: "flex", gap: 8 }}>
              <Select value={line.productId} style={{ flex: 1 }}
                onChange={e => setLines(ls => ls.map((l, j) => j === i ? { ...l, productId: e.target.value } : l))}>
                <option value="">Select a product…</option>
                {products.filter(p => p.quantity > 0).map(p => (
                  <option key={p.id} value={p.id}>
                    {productName(p)}{p.size ? ` · ${p.size}` : ""} — {p.quantity} in stock
                  </option>
                ))}
              </Select>
              <Input type="number" min="1" placeholder="Qty" value={line.quantity} style={{ width: 90 }}
                onChange={e => setLines(ls => ls.map((l, j) => j === i ? { ...l, quantity: e.target.value } : l))} />
              <button type="button" aria-label={`Remove line ${i + 1}`}
                onClick={() => setLines(ls => ls.filter((_, j) => j !== i))}
                style={{ background: "none", border: "none", color: "var(--muted)", padding: 6 }}>
                <X size={15} />
              </button>
            </div>
            {/* The shop cannot list a garment filed under nothing, so say so
                here rather than letting the send fail later. */}
            {picked && (
              <button type="button" onClick={() => openFiling(picked)}
                style={{
                  marginTop: 4, display: "flex", alignItems: "center", gap: 6,
                  background: "none", border: "none", padding: "2px 0",
                  fontSize: 12, fontWeight: 600, cursor: "pointer",
                  color: filed ? "var(--muted)" : "var(--danger, #c0392b)",
                }}>
                {filed ? (
                  <>
                    <Tag size={12} />
                    {picked.shopCategoryName || "Filed"}
                    {" · "}
                    {picked.shopChannel === "ONLINE" ? "Online only"
                      : picked.shopChannel === "WALKIN" ? "Walk-in only" : "Online & walk-in"}
                    <span style={{ textDecoration: "underline" }}>change</span>
                  </>
                ) : (
                  <>
                    <AlertTriangle size={12} />
                    Not filed for the shop — pick a category
                  </>
                )}
              </button>
            )}
            </div>
          );})}
          <Button variant="secondary" onClick={() => setLines(ls => [...ls, { productId: "", quantity: "" }])}
            style={{ fontSize: 12, padding: "5px 10px" }}>
            + Add product
          </Button>

          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginTop: 14 }}>
            <Field label="Transporter"><Input value={lr.transporterName} onChange={e => setLr(p => ({ ...p, transporterName: e.target.value }))} /></Field>
            <Field label="LR number"><Input value={lr.lrNumber} onChange={e => setLr(p => ({ ...p, lrNumber: e.target.value }))} /></Field>
            <Field label="Vehicle"><Input value={lr.vehicleNumber} onChange={e => setLr(p => ({ ...p, vehicleNumber: e.target.value }))} /></Field>
            <Field label="Driver phone"><Input value={lr.driverPhone} onChange={e => setLr(p => ({ ...p, driverPhone: e.target.value }))} /></Field>
          </div>
          {err && <ErrorBanner msg={err} />}
        </Modal>
      )}

      {/* ── what the shop's page needs about one garment ── */}
      {filing && (
        <Modal title={`File ${productName(filing.product)} for the shop`}
          onClose={() => { setFiling(null); setErr(""); }}
          footer={
            <>
              <Button variant="secondary" onClick={() => { setFiling(null); setErr(""); }}>Cancel</Button>
              <Button variant="primary" onClick={saveFiling} disabled={busy}>
                {busy ? "Saving…" : "Save"}
              </Button>
            </>
          }>
          <ShopListing
            categories={shopCats ?? []}
            draft={filing.draft}
            onChange={draft => setFiling(f => (f ? { ...f, draft } : f))}
            onCreateCategory={async name => {
              const data = await onMutate(
                `mutation C($name:String!){createShopCategory(name:$name){category{id name}}}`,
                { name },
              );
              const made = data?.createShopCategory?.category;
              if (!made?.id) throw new Error("The shop did not take the category.");
              setShopCats(cs => [...(cs ?? []), made]);
              return String(made.id);
            }}
          />
          {err && <ErrorBanner msg={err} />}
        </Modal>
      )}

      {/* ── one consignment ── */}
      {live && (
        <Modal title={live.dispatchNumber}
          subtitle={`${live.store.name} · ${STATUS_LABEL[live.status] || live.status}`}
          width={680} onClose={() => setOpen(null)}
          footer={
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              {live.status === "DRAFT" && canManage && (
                <>
                  <Button variant="primary" onClick={() => pack(false)} disabled={busy || !packedAll}>
                    <Package size={14} /> Close cartons
                  </Button>
                  {!packedAll && packedSome && (
                    <Button variant="secondary" onClick={() => pack(true)} disabled={busy}>
                      Pack short on purpose
                    </Button>
                  )}
                </>
              )}
              {(live.status === "PACKED" || live.status === "FAILED") && canManage && (
                <Button variant="primary" onClick={send} disabled={busy}>
                  <Send size={14} /> {live.status === "FAILED" ? "Try the shop again" : "Tell the shop"}
                </Button>
              )}
              {["DRAFT", "PACKED", "FAILED"].includes(live.status) && canManage && (
                <Button variant="danger" onClick={cancel} disabled={busy}>Cancel</Button>
              )}
              <Button variant="secondary" onClick={() => setOpen(null)}>Close</Button>
            </div>
          }>
          {live.status === "ACKNOWLEDGED" && (
            <div style={{ padding: "10px 12px", borderRadius: 9, background: "#10b98118", fontSize: 13, marginBottom: 12 }}>
              The shop booked this in as receipt <strong>#{live.receiptId}</strong>. It will not be sent again —
              sending twice would add the stock a second time.
            </div>
          )}
          {live.status === "FAILED" && (
            <div style={{ padding: "10px 12px", borderRadius: 9, background: "#ef444418", fontSize: 13, marginBottom: 12, lineHeight: 1.6 }}>
              <strong>Did not get through.</strong> {live.lastError}
              <div style={{ color: "var(--muted)", marginTop: 6 }}>
                It is not retried on its own: a call that timed out may already have landed. Check the
                shop&apos;s goods-in log for <strong>{live.dispatchNumber}</strong> before trying again.
              </div>
            </div>
          )}

          {live.status === "DRAFT" && canManage && (
            <div style={{ border: "1px dashed var(--line)", borderRadius: 10, padding: "12px 14px", marginBottom: 14 }}>
              <div style={{ fontSize: 12, fontWeight: 700, color: "var(--muted)", marginBottom: 8, textTransform: "uppercase", letterSpacing: 0.5 }}>
                Scan into the carton
              </div>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                <Button variant="primary" onClick={() => setScanning(true)}>
                  <ScanLine size={14} /> Scan
                </Button>
                <Input placeholder="…or type the barcode" value={manualCode} style={{ flex: 1, minWidth: 180 }}
                  onChange={e => setManualCode(e.target.value)}
                  onKeyDown={e => { if (e.key === "Enter") { e.preventDefault(); scan(manualCode); } }} />
                <Button variant="secondary" onClick={() => scan(manualCode)} disabled={busy || !manualCode.trim()}>
                  Add
                </Button>
              </div>
              <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 8 }}>
                The manifest becomes what was actually scanned, so a short consignment is found here —
                with the goods still in reach — instead of at the shop tomorrow.
              </div>
            </div>
          )}

          <div style={{ border: "1px solid var(--line)", borderRadius: 10, overflow: "hidden" }}>
            <div style={{
              display: "grid", gridTemplateColumns: "1fr 90px 90px", gap: 8, padding: "8px 12px",
              background: "var(--canvas)", fontSize: 11, fontWeight: 700, color: "var(--muted)",
              textTransform: "uppercase", letterSpacing: 0.5,
            }}>
              <span>Product</span><span>Packed</span><span>Cost</span>
            </div>
            {live.items.map(item => {
              const short = item.packedQuantity < item.quantity;
              return (
                <div key={item.id} style={{
                  display: "grid", gridTemplateColumns: "1fr 90px 90px", gap: 8,
                  padding: "9px 12px", alignItems: "center", borderTop: "1px solid var(--line)",
                }}>
                  <span style={{ fontSize: 13 }}>
                    {productName(item.finishedProduct)}
                    {item.finishedProduct.size ? ` · ${item.finishedProduct.size}` : ""}
                    <span style={{ color: "var(--muted)", fontFamily: "monospace", fontSize: 11 }}>
                      {" "}{item.finishedProduct.barcode}
                    </span>
                  </span>
                  <span style={{
                    fontSize: 13, fontWeight: 700,
                    color: short && live.status === "DRAFT" ? "#b45309" : "inherit",
                  }}>
                    {item.packedQuantity} / {item.quantity}
                  </span>
                  <span style={{ fontSize: 13, color: "var(--muted)" }}>{formatMoney(item.unitCost)}</span>
                </div>
              );
            })}
          </div>
          {err && <ErrorBanner msg={err} />}
        </Modal>
      )}

      {scanning && (
        <BarcodeScanner onDetected={code => { setScanning(false); scan(code); }} onClose={() => setScanning(false)} />
      )}

      {/* ── goods back from the shop ── */}
      {returning && (
        <Modal title="Goods Back" subtitle="Stock returning from the shop into this godown."
          width={600} onClose={() => setReturning(false)} onSubmit={saveReturn}
          footer={
            <div style={{ display: "flex", gap: 10 }}>
              <Button variant="primary" type="submit" disabled={busy} style={{ flex: 1 }}>
                {busy ? "Recording…" : "Take it back in"}
              </Button>
              <Button variant="secondary" onClick={() => setReturning(false)}>Cancel</Button>
            </div>
          }>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
            <Field label="From which shop *">
              <Select value={ret.storeId} onChange={e => setRet(p => ({ ...p, storeId: e.target.value }))}>
                <option value="">Select…</option>
                {stores.filter(s => s.active).map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
              </Select>
            </Field>
            <Field label="Why">
              <Select value={ret.reason} onChange={e => setRet(p => ({ ...p, reason: e.target.value }))}>
                <option value="UNSOLD">Unsold / season over</option>
                <option value="DAMAGED">Damaged</option>
                <option value="WRONG_ITEM">Wrong item sent</option>
                <option value="OTHER">Other</option>
              </Select>
            </Field>
          </div>

          <label style={{ display: "flex", gap: 8, alignItems: "center", fontSize: 13, margin: "10px 0" }}>
            <input type="checkbox" checked={ret.restock}
              onChange={e => setRet(p => ({ ...p, restock: e.target.checked }))} />
            Put it back into sellable stock
          </label>
          <div style={{ fontSize: 11, color: "var(--muted)", marginBottom: 12, lineHeight: 1.55 }}>
            Turn this off for goods that came back unsellable — they are recorded as returned, but not
            counted as stock you can sell again.
          </div>

          {retLines.map((line, i) => (
            <div key={i} style={{ display: "flex", gap: 8, marginBottom: 8 }}>
              <Select value={line.productId} style={{ flex: 1 }}
                onChange={e => setRetLines(ls => ls.map((l, j) => j === i ? { ...l, productId: e.target.value } : l))}>
                <option value="">Select a product…</option>
                {products.map(p => (
                  <option key={p.id} value={p.id}>
                    {productName(p)}{p.size ? ` · ${p.size}` : ""} — {p.sku}
                  </option>
                ))}
              </Select>
              <Input type="number" min="1" placeholder="Qty" value={line.quantity} style={{ width: 90 }}
                onChange={e => setRetLines(ls => ls.map((l, j) => j === i ? { ...l, quantity: e.target.value } : l))} />
              <button type="button" aria-label={`Remove line ${i + 1}`}
                onClick={() => setRetLines(ls => ls.filter((_, j) => j !== i))}
                style={{ background: "none", border: "none", color: "var(--muted)", padding: 6 }}>
                <X size={15} />
              </button>
            </div>
          ))}
          <Button variant="secondary" onClick={() => setRetLines(ls => [...ls, { productId: "", quantity: "" }])}
            style={{ fontSize: 12, padding: "5px 10px" }}>
            + Add product
          </Button>

          <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 12, lineHeight: 1.55 }}>
            The shop&apos;s own count is not changed from here. The only way to lower it over there is to
            set an absolute number, and a number read a moment ago is already stale if their till sold
            one — writing it back would quietly erase that sale. This shows up as a difference in the
            check above until their own count catches up.
          </div>
          {err && <ErrorBanner msg={err} />}
        </Modal>
      )}

      {/* ── link a product to the shop's catalogue ── */}
      {linking && (
        <Modal title="Link to the shop's catalogue"
          subtitle={`${productName(linking)}${linking.size ? ` · ${linking.size}` : ""} — ${linking.sku}`}
          width={520} onClose={() => setLinking(null)}
          footer={<Button variant="secondary" onClick={() => setLinking(null)}>Cancel</Button>}>
          <div style={{ fontSize: 13, color: "var(--muted)", lineHeight: 1.6, marginBottom: 12 }}>
            Only for a garment the shop already holds under a code of its own — sending settles
            every other case by itself. Pick the thing their till sells: where a product has sizes
            or colours over there, each one is listed separately.
          </div>
          <Input placeholder="Search their list…" value={catalogueSearch} autoFocus
            onChange={e => { setCatalogueSearch(e.target.value); }}
            onKeyDown={e => { if (e.key === "Enter") { e.preventDefault(); loadCatalogue(catalogueSearch); } }} />
          <div style={{ fontSize: 12, color: "var(--muted)", margin: "6px 0 10px" }}>
            Press Enter to search.
          </div>

          {catalogueBusy ? (
            <div style={{ padding: "28px 0", textAlign: "center", color: "var(--muted)", fontSize: 13 }}>
              Reading the shop&apos;s list…
            </div>
          ) : (catalogue ?? []).length === 0 ? (
            <div style={{ padding: "22px 0", textAlign: "center", color: "var(--muted)", fontSize: 13 }}>
              {catalogue === null ? "" : "Nothing on their list matches that."}
            </div>
          ) : (
            <div style={{ maxHeight: 320, overflowY: "auto", border: "1px solid var(--line)", borderRadius: 10 }}>
              {(catalogue ?? []).map(entry => (
                <button type="button" key={`${entry.productId}-${entry.variantId ?? 0}`}
                  onClick={() => linkTo(entry)} disabled={busy}
                  style={{
                    display: "block", width: "100%", textAlign: "left", cursor: "pointer",
                    padding: "10px 12px", border: "none", borderTop: "1px solid var(--line)",
                    background: "transparent", color: "var(--ink)", fontSize: 14,
                  }}>
                  {entry.label}
                  <span style={{ display: "block", fontSize: 11.5, color: "var(--muted)", marginTop: 2 }}>
                    product {entry.productId}
                    {entry.variantId ? ` · variant ${entry.variantId}` : ""}
                    {entry.barcode ? ` · ${entry.barcode}` : " · no barcode over there"}
                  </span>
                </button>
              ))}
            </div>
          )}
          {err && <ErrorBanner msg={err} />}
        </Modal>
      )}
    </div>
  );
}
