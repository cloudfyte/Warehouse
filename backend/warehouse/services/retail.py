"""
Sending stock from this godown to the retail shop.

The shop is one subsite over there — its own products, its own stores, its own
tenant boundary. Everything here is pinned to that one subsite, and a
consignment moves through a state machine whose whole purpose is that stock
leaves this building exactly once and lands over there exactly once.

Where the counting happens matters:

  DRAFT   lines are being written. Nothing has moved.
  PACKED  the cartons are scanned shut. Stock has LEFT this warehouse.
  SENT    the retail side has been told. It may or may not have heard us.
  ACKED   the retail side gave us a receipt id. It definitely heard us.

Stock leaves at PACKED rather than at SENT because that is when it physically
leaves — a lorry that has gone has gone whether or not the API call worked.
"""
import json
import urllib.error
import urllib.request
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from graphql import GraphQLError

from warehouse.models import (
    EmployeeProfile, FinishedProduct, RetailChannel, RetailDispatch,
    RetailDispatchItem, RetailProductLink, RetailReturn, RetailReturnItem,
    RetailStore,
)
from warehouse.permissions import get_scoped, get_warehouse, require_role

_MANAGE = (EmployeeProfile.Role.ADMIN, EmployeeProfile.Role.MANAGER,
           EmployeeProfile.Role.STORE_KEEPER)
_ADMIN = (EmployeeProfile.Role.ADMIN,)


# ── the channel ───────────────────────────────────────────────────────────────

def get_channel():
    """The one subsite this warehouse ships to, or None before it is set up."""
    return RetailChannel.objects.filter(pk=1).first()


def _require_channel():
    channel = get_channel()
    if not channel or not channel.active:
        raise GraphQLError(
            "No retail shop is connected yet. Set the subsite up under "
            "Settings before dispatching anything to it."
        )
    return channel


def configure_channel(*, user, subsite_id, subsite_name, api_url,
                      service_username=None, service_password=None, api_key=None,
                      active=None):
    """Point this warehouse at its retail subsite. Admin only, and only one."""
    require_role(user, *_ADMIN)
    if int(subsite_id) <= 0:
        raise GraphQLError("The subsite id must be a positive number.")

    channel = get_channel() or RetailChannel()
    channel.subsite_id = int(subsite_id)
    channel.subsite_name = (subsite_name or "").strip()
    channel.api_url = (api_url or "").strip()
    if service_username is not None:
        channel.service_username = service_username.strip()
    # Blank means "leave the stored password alone", the same rule the mail and
    # messaging credentials follow. Erasing one is done by disabling the channel.
    if service_password:
        channel.service_password = service_password
    # Same rule as the password: blank leaves the stored one alone, so the form
    # need not hand a secret back to the browser to keep it.
    if api_key:
        channel.api_key = api_key.strip()
    if active is not None:
        channel.active = active
    channel.save()
    return channel


def add_store(*, user, building_id, name):
    """Register a store of that subsite as somewhere goods can be sent."""
    require_role(user, *_ADMIN)
    channel = _require_channel()
    if int(building_id) <= 0:
        raise GraphQLError("The store id must be a positive number.")
    if not (name or "").strip():
        raise GraphQLError("Give the store a name.")

    store, created = RetailStore.objects.get_or_create(
        channel=channel, building_id=int(building_id),
        defaults={"name": name.strip()},
    )
    if not created:
        store.name = name.strip()
        store.active = True
        store.save(update_fields=["name", "active"])
    return store


# ── the catalogue mapping ─────────────────────────────────────────────────────

def link_product(*, user, finished_product_id, product_id, variant_id=None):
    """Say which product over there this product is. Never inferred."""
    require_role(user, *_MANAGE)
    _require_channel()
    product = get_scoped(user, FinishedProduct, finished_product_id)
    if int(product_id) <= 0:
        raise GraphQLError("The retail product id must be a positive number.")

    link, _ = RetailProductLink.objects.update_or_create(
        finished_product=product,
        defaults={
            "product_id": int(product_id),
            "variant_id": int(variant_id) if variant_id else None,
            "linked_by": user,
        },
    )
    return link


def unlink_product(*, user, finished_product_id):
    require_role(user, *_MANAGE)
    RetailProductLink.objects.filter(finished_product_id=finished_product_id).delete()
    return True


# ── the consignment ───────────────────────────────────────────────────────────

def create_dispatch(*, user, store_id, warehouse_id, lines, dispatch_date=None, notes="",
                    transporter_name="", lr_number="", vehicle_number="",
                    driver_phone="", photos=""):
    """
    Open a consignment. Nothing moves yet — this is the packing list.

    lines = [{finished_product_id, quantity}]
    """
    require_role(user, *_MANAGE)
    channel = _require_channel()
    warehouse = get_warehouse(user, warehouse_id)

    try:
        store = RetailStore.objects.get(pk=store_id, channel=channel, active=True)
    except RetailStore.DoesNotExist as exc:
        raise GraphQLError("That store is not one this warehouse ships to.") from exc

    if not lines:
        raise GraphQLError("A consignment needs at least one product in it.")

    with transaction.atomic():
        dispatch = RetailDispatch.objects.create(
            store=store, from_warehouse=warehouse, created_by=user,
            dispatch_date=dispatch_date, notes=(notes or "").strip(),
            transporter_name=transporter_name.strip(), lr_number=lr_number.strip(),
            vehicle_number=vehicle_number.strip(), driver_phone=driver_phone.strip(),
            photos=photos or "",
        )
        seen = set()
        for line in lines:
            product = get_scoped(user, FinishedProduct, line["finished_product_id"])
            if product.pk in seen:
                raise GraphQLError(f"{product.sku} is listed twice on this consignment.")
            seen.add(product.pk)
            if product.warehouse_id != warehouse.id:
                raise GraphQLError(
                    f"{product.sku} is in {product.warehouse.name}, not {warehouse.name}. "
                    f"A consignment leaves one warehouse."
                )
            quantity = int(line.get("quantity") or 0)
            if quantity <= 0:
                raise GraphQLError(f"How many of {product.sku} are you sending?")
            RetailDispatchItem.objects.create(
                dispatch=dispatch, finished_product=product,
                quantity=quantity, unit_cost=product.cost_price,
            )
    return dispatch


def scan_into_dispatch(*, user, id, barcode):
    """
    Scan one garment into the carton.

    The manifest becomes what was actually scanned rather than what someone
    typed, so a short consignment is found here — at the loading bay, with the
    goods still in reach — instead of at the shop a day later.
    """
    require_role(user, *_MANAGE)
    code = (barcode or "").strip()
    if not code:
        raise GraphQLError("Nothing was scanned.")

    with transaction.atomic():
        dispatch = _locked(id)
        if dispatch.status != RetailDispatch.Status.DRAFT:
            raise GraphQLError(
                f"{dispatch.dispatch_number} is {dispatch.get_status_display().lower()} — "
                f"its cartons are already closed."
            )

        # A reprice mints a new code and retires the old one, so a garment
        # tagged before that still scans. Matching only the current code would
        # reject stock that is genuinely on the list.
        item = next(
            (i for i in dispatch.items.select_related("finished_product")
             if i.finished_product.barcode == code
             or code in i.finished_product.past_codes()),
            None,
        )
        if item is None:
            raise GraphQLError(
                f"{code} is not on consignment {dispatch.dispatch_number}. "
                f"Add the product to the list first, or check the carton."
            )
        if item.packed_quantity >= item.quantity:
            raise GraphQLError(
                f"All {item.quantity} of {item.finished_product.sku} are already "
                f"packed. Raise the line if you are sending more."
            )
        item.packed_quantity += 1
        item.save(update_fields=["packed_quantity"])
    return item


def pack_dispatch(*, user, id, allow_short=False):
    """
    Close the cartons. This is where stock leaves the building.

    Every line has to name a product over there before anything moves: a
    consignment that cannot be described to the shop should not be on a lorry.
    """
    require_role(user, *_MANAGE)
    _require_channel()

    with transaction.atomic():
        dispatch = _locked(id)
        if dispatch.status != RetailDispatch.Status.DRAFT:
            raise GraphQLError(f"{dispatch.dispatch_number} is already packed.")

        items = list(dispatch.items.select_related("finished_product"))
        if not items:
            raise GraphQLError("There is nothing on this consignment.")


        short = [i for i in items if i.packed_quantity < i.quantity]
        if short and not allow_short:
            detail = ", ".join(
                f"{i.finished_product.sku} ({i.packed_quantity} of {i.quantity})"
                for i in short)
            raise GraphQLError(
                f"Not everything is in the carton: {detail}. Scan the rest, or "
                f"pack it short on purpose to send what is actually there."
            )

        # Packing short sends what is in the carton, not what was hoped for.
        for item in items:
            if item.packed_quantity < item.quantity:
                item.quantity = item.packed_quantity
                item.save(update_fields=["quantity"])

        dispatch.items.filter(quantity=0).delete()
        if not dispatch.items.exists():
            raise GraphQLError("Nothing was scanned into this consignment.")

        # The stock physically leaves now. Locked per product so two people
        # packing two consignments cannot both take the last piece.
        for item in dispatch.items.select_related("finished_product"):
            product = FinishedProduct.objects.select_for_update().get(
                pk=item.finished_product_id)
            if product.quantity < item.quantity:
                raise GraphQLError(
                    f"Only {product.quantity} of {product.sku} left in stock, "
                    f"but the carton has {item.quantity}."
                )
            product.quantity -= item.quantity
            product.save(update_fields=["quantity", "updated_at"])

        dispatch.status = RetailDispatch.Status.PACKED
        dispatch.packed_at = timezone.now()
        dispatch.packed_by = user
        dispatch.save(update_fields=["status", "packed_at", "packed_by", "updated_at"])
    return dispatch


def cancel_dispatch(*, user, id):
    """Call it off. Stock already out of the building comes back."""
    require_role(user, *_MANAGE)
    with transaction.atomic():
        dispatch = _locked(id)
        if dispatch.status in (RetailDispatch.Status.SENT,
                               RetailDispatch.Status.ACKNOWLEDGED):
            raise GraphQLError(
                f"{dispatch.dispatch_number} has already gone to the shop. "
                f"Send it back as a return instead of cancelling it."
            )
        if dispatch.status == RetailDispatch.Status.CANCELLED:
            return dispatch

        if dispatch.status in (RetailDispatch.Status.PACKED,
                               RetailDispatch.Status.FAILED):
            for item in dispatch.items.select_related("finished_product"):
                product = FinishedProduct.objects.select_for_update().get(
                    pk=item.finished_product_id)
                product.quantity += item.quantity
                product.save(update_fields=["quantity", "updated_at"])

        dispatch.status = RetailDispatch.Status.CANCELLED
        dispatch.save(update_fields=["status", "updated_at"])
    return dispatch


def _locked(id):
    try:
        return RetailDispatch.objects.select_for_update().get(pk=id)
    except RetailDispatch.DoesNotExist as exc:
        raise GraphQLError("Consignment not found.") from exc


# ── telling the shop ──────────────────────────────────────────────────────────

# The shop takes a key identifying one logical submission: a retry carrying the
# same one gives back the original receipt instead of recording — and applying —
# a second one. The consignment number is exactly that, so a send that times out
# without an answer can be repeated without doubling their stock.
_RECORD_RECEIPT = (
    "mutation R($hms:Int!,$building:Int!,$items:[StockReceiptItemInput!]!,"
    "$notes:String,$key:String){"
    "recordStockReceipt(hmsId:$hms,buildingId:$building,items:$items,"
    "notes:$notes,idempotencyKey:$key)"
    "{success message receipt{id}}}"
)


def send_dispatch(*, user, id, _transport=None):
    """
    Tell the shop what is coming.

    The one rule here: a consignment lands over there exactly once. The shop
    settles that itself — the consignment number goes over as the key for the
    submission, and a repeat of it returns the first receipt rather than
    applying a second. A consignment already acknowledged here refuses to send
    again on top of that, so the question is answered on both sides.

    Where the shop has given this warehouse a key of its own, the whole
    consignment goes through one door that creates what they have never seen
    and adds what arrived. Without a key it is the long way round: read their
    catalogue, create the missing, then book the stock.

    A call that fails without an answer is the dangerous case: it may or may
    not have landed. That leaves the consignment FAILED and waiting for a human
    rather than retrying on its own, because an automatic retry is exactly how
    stock gets doubled.
    """
    require_role(user, *_MANAGE)
    channel = _require_channel()
    post = _transport or _post

    through_the_door = bool(getattr(channel, "api_key", ""))

    # Anything not on their catalogue yet is added to it first, under the
    # barcode already printed on its tag. Done before the row is locked,
    # because these are calls over the wire and a database lock held across
    # them blocks the rest of the warehouse. The door does this itself, so
    # this whole step belongs to the long way round.
    pending = [i.finished_product for i in
               RetailDispatch.objects.get(pk=id).items.select_related(
                   "finished_product__item_type", "finished_product__cloth_color")]

    # A garment bought in arrives priced at what it cost, as a placeholder for
    # somebody to replace. Sent like that, the shop puts it on the shelf at our
    # cost and sells it for no margin — so an unpriced garment does not leave.
    # A deliberate markdown below cost is somebody's decision and is allowed.
    # A garment with no category lands on the site unbrowsable — it exists, but
    # nobody shopping can reach it. Cheaper to stop here than to find out later.
    uncategorised = [p for p in pending if not p.shop_category_id]
    if uncategorised and through_the_door:
        raise GraphQLError(
            "File these under a category on the shop's site before sending them — "
            "without one the shop cannot list them: "
            + ", ".join(f"{_shop_name(p)} ({p.sku})" for p in uncategorised[:6])
            + ("…" if len(uncategorised) > 6 else "")
        )

    unpriced = [p for p in pending
                if (p.sale_price or 0) <= 0 or p.sale_price == p.cost_price]
    if unpriced:
        raise GraphQLError(
            "Price these before they go to the shop — they are still at cost, "
            "and the shop would sell them for no margin: "
            + ", ".join(f"{_shop_name(p)} ({p.sku})" for p in unpriced[:6])
            + ("…" if len(unpriced) > 6 else "")
        )
    with transaction.atomic():
        dispatch = _locked(id)
        if dispatch.status == RetailDispatch.Status.ACKNOWLEDGED:
            raise GraphQLError(
                f"{dispatch.dispatch_number} has already landed at the shop "
                f"(their receipt #{dispatch.receipt_id}). Sending it again "
                f"would add the stock a second time."
            )
        if dispatch.status not in (RetailDispatch.Status.PACKED,
                                   RetailDispatch.Status.FAILED,
                                   RetailDispatch.Status.SENT):
            raise GraphQLError(
                f"{dispatch.dispatch_number} is {dispatch.get_status_display().lower()}. "
                f"Pack it before sending it."
            )

        dispatch.status = RetailDispatch.Status.SENT
        dispatch.sent_at = timezone.now()
        dispatch.sent_by = user
        dispatch.attempts += 1
        dispatch.save(update_fields=["status", "sent_at", "sent_by", "attempts", "updated_at"])

    try:
        if through_the_door:
            try:
                receipt_id = _send_through_the_door(dispatch, channel, post, user)
            except DoorNotThere:
                receipt_id = _send_the_long_way(dispatch, channel, post, user)
        else:
            receipt_id = _send_the_long_way(dispatch, channel, post, user)
    except Exception as exc:  # noqa: BLE001 — every failure is the same failure here
        return _failed(dispatch, str(exc))

    dispatch.status = RetailDispatch.Status.ACKNOWLEDGED
    dispatch.receipt_id = int(receipt_id)
    dispatch.acknowledged_at = timezone.now()
    dispatch.last_error = ""
    dispatch.save(update_fields=["status", "receipt_id", "acknowledged_at",
                                 "last_error", "updated_at"])
    return dispatch


# The shop's own words for where a thing may be sold. dine_in is a restaurant's
# and a garment should never carry it.
SHOP_CHANNELS = {
    FinishedProduct.ShopChannel.BOTH: ["website", "pos"],
    FinishedProduct.ShopChannel.ONLINE: ["website"],
    FinishedProduct.ShopChannel.WALKIN: ["pos"],
}

_SHOP_CATEGORIES = "{warehouseShopCategories{id name}}"

_MAKE_CATEGORY = (
    "mutation C($n:String!){warehouseCreateShopCategory(name:$n)"
    "{success message category{id name}}}"
)

_THROUGH_THE_DOOR = (
    "mutation W($b:Int!,$c:String!,$i:[WarehouseIntakeItem!]!,$n:String){"
    "warehouseReceiveConsignment(buildingId:$b,consignment:$c,items:$i,notes:$n)"
    "{success message alreadyDone receiptId "
    "lines{barcode productId variantId created quantityAdded stockNow}}}"
)


class DoorNotThere(Exception):
    """This shop's API has no godown door — it has not been deployed yet."""


def _door_is_missing(exc):
    """Their schema not knowing the mutation is not a refusal, it is an old shop.

    Deploys land one side at a time, and either order has to be survivable: a
    warehouse that insists on a door the shop has not got yet would stop every
    consignment until somebody noticed. So an unknown-field answer sends us the
    long way round instead, and a real refusal still fails as a refusal.
    """
    said = str(exc)
    return ("warehouseReceiveConsignment" in said
            or "WarehouseIntakeItem" in said) and (
        "Cannot query field" in said or "Unknown type" in said
        or "Unknown argument" in said or "unknown field" in said.lower())


def _send_through_the_door(dispatch, channel, post, user):
    """One call: the shop takes the garments and the count in the same breath.

    The long way round was three calls — read their catalogue, create what was
    missing, then book the stock — each needing rights of its own, and each a
    place to fail halfway with the carton already packed. The door takes the
    barcode as the identity and settles create-or-top-up on their side, where
    it belongs.

    The consignment is grouped on the way out: rows that are the same size of
    the same colour of the same garment go over as one line, because that is one
    thing on the shop's shelf. We mint a barcode per stock row, so those rows
    carry different numbers and the tags are already on the garments — the extra
    numbers ride along as aliases so every tag reaches the one count. Nothing
    here changes a barcode; grouping happens in the message, not in our records.
    """
    groups = {}
    for item in dispatch.items.select_related(
            "finished_product__item_type", "finished_product__cloth_color"):
        garment = item.finished_product
        size = (garment.size or "").strip()
        listing = _shop_listing_name(garment)
        # Without a size there is no variant to group into, and merging two
        # sizeless garments that happen to share a name would add their counts
        # together wrongly. Those stay one line each, as they are today.
        key = (listing.strip().lower(), size) if size else ("", garment.barcode)
        quantity = item.packed_quantity or item.quantity

        group = groups.get(key)
        if group is None:
            entry = {
                "barcode": garment.barcode,
                "name": listing,
                "quantity": quantity,
                "price": float(garment.sale_price or 0),
                "cost": float(item.unit_cost or 0),
                # Everything the shop's product page wants, so a garment arrives
                # as a listing somebody can browse to rather than a bare row.
                "categoryId": garment.shop_category_id,
                "description": garment.shop_description or "",
                "hsnCode": garment.hsn_code or "",
                "salesChannels": SHOP_CHANNELS[garment.shop_channel],
            }
            if size:
                entry["variantOption"] = "Size"
                entry["variantValue"] = size
            if garment.gst_percentage is not None:
                entry["gstPercentage"] = float(garment.gst_percentage)
            groups[key] = {"entry": entry, "members": [item],
                           "spent": entry["cost"] * quantity}
            continue

        entry = group["entry"]
        entry["quantity"] += quantity
        # Rows merge, so the cost on their goods-in row has to be what the
        # merged quantity actually cost — the first row's price would be a
        # number somebody reconciles against and finds wrong.
        group["spent"] += float(item.unit_cost or 0) * quantity
        entry["cost"] = round(group["spent"] / entry["quantity"], 2)
        if garment.barcode != entry["barcode"]:
            aliases = entry.setdefault("aliases", [])
            if garment.barcode not in aliases:
                aliases.append(garment.barcode)
        group["members"].append(item)

    try:
        result = post(channel, _THROUGH_THE_DOOR, {
            "b": dispatch.store.building_id,
            "c": dispatch.dispatch_number,
            "i": [g["entry"] for g in groups.values()],
            "n": f"Godown — {dispatch.from_warehouse.name}",
        })
    except Exception as exc:  # noqa: BLE001
        if _door_is_missing(exc):
            raise DoorNotThere() from exc
        raise
    said = (result or {}).get("warehouseReceiveConsignment") or {}
    if not said.get("success"):
        raise RuntimeError(said.get("message") or "The shop did not take the consignment.")

    # Their ids come back with the garments, so the link is made from what
    # actually happened rather than from a lookup that might disagree. A line
    # answers for the whole group, so every row that was folded into it links to
    # the same listing and the same size.
    by_barcode = {ln.get("barcode"): ln for ln in (said.get("lines") or [])}
    for group in groups.values():
        line = by_barcode.get(group["entry"]["barcode"])
        if not line or not line.get("productId"):
            continue
        for item in group["members"]:
            RetailProductLink.objects.update_or_create(
                finished_product=item.finished_product,
                defaults={"product_id": int(line["productId"]),
                          "variant_id": int(line["variantId"]) if line.get("variantId") else None,
                          "linked_by": user},
            )
    return said.get("receiptId")


def shop_categories(*, user, _transport=None):
    """The shop's own category list, for picking one here.

    Fetched live rather than mirrored: the shop's staff add categories too, and
    a stale copy here would file garments under something that no longer exists.
    """
    require_role(user, *_MANAGE)
    channel = _require_channel()
    post = _transport or _post
    try:
        data = post(channel, _SHOP_CATEGORIES, {})
    except Exception as exc:  # noqa: BLE001
        raise GraphQLError(f"Could not read the shop's categories: {exc}") from exc
    return data.get("warehouseShopCategories") or []


def create_shop_category(*, user, name, _transport=None):
    """Add a category to the shop's site without leaving the warehouse."""
    require_role(user, *_MANAGE)
    name = (name or "").strip()
    if not name:
        raise GraphQLError("Give the category a name.")
    channel = _require_channel()
    post = _transport or _post
    try:
        data = post(channel, _MAKE_CATEGORY, {"n": name})
    except Exception as exc:  # noqa: BLE001
        raise GraphQLError(f"The shop would not take the category: {exc}") from exc
    said = (data or {}).get("warehouseCreateShopCategory") or {}
    if not said.get("success"):
        raise GraphQLError(said.get("message") or "The shop would not take the category.")
    return said.get("category")


def set_shop_listing(*, user, finished_product_id, category_id=None,
                     category_name="", description=None, hsn_code=None,
                     gst_percentage=None, channel=None):
    """Record what the shop's product page needs for this garment."""
    require_role(user, *_MANAGE)
    garment = FinishedProduct.objects.filter(pk=finished_product_id).first()
    if garment is None:
        raise GraphQLError("No such garment.")
    if channel and channel not in FinishedProduct.ShopChannel.values:
        raise GraphQLError("Pick online, walk-in, or both.")

    changed = []
    for field, value in (("shop_category_id", category_id),
                         ("shop_category_name", category_name or None),
                         ("shop_description", description),
                         ("hsn_code", hsn_code),
                         ("gst_percentage", gst_percentage),
                         ("shop_channel", channel)):
        if value is not None:
            setattr(garment, field, value)
            changed.append(field)
    if changed:
        garment.save(update_fields=changed + ["updated_at"])
    return garment


def _send_the_long_way(dispatch, channel, post, user):
    """Three calls, for a shop with no door: catalogue, create, then book.

    Kept because a shop that has issued no key still works this way, and
    because a warehouse deployed ahead of its shop falls back to it.
    """
    pending = [i.finished_product for i in
               dispatch.items.select_related("finished_product")]
    missing = [p for p in pending
               if not RetailProductLink.objects.filter(finished_product=p).exists()]
    if missing:
        data = post(channel, _LIST_PRODUCTS,
                    {"hms": channel.subsite_id, "limit": 2000})
        listing = data.get("listProducts") or []
        catalogue = _shop_barcodes(listing)
        blanks = _unbarcoded(listing)
        for product in missing:
            ensure_shop_product(user=user, product=product, channel=channel,
                                post=post, catalogue=catalogue, blanks=blanks,
                                building_id=dispatch.store.building_id)

    items = []
    for item in dispatch.items.select_related("finished_product"):
        link = RetailProductLink.objects.filter(
            finished_product=item.finished_product).first()
        if not link:
            raise RuntimeError(
                f"{item.finished_product.sku} is not on the shop's catalogue "
                f"and could not be added to it.")
        entry = {"quantity": item.quantity, "unitCost": float(item.unit_cost)}
        # A variant is the sellable thing when the product has them; the
        # product itself is, when it does not.
        if link.variant_id:
            entry["variantId"] = link.variant_id
        else:
            entry["productId"] = link.product_id
        items.append(entry)

    result = post(channel, _RECORD_RECEIPT, {
        "hms": channel.subsite_id,
        "building": dispatch.store.building_id,
        "items": items,
        # The consignment number is the only thing tying their goods-in row
        # back to ours. It is what a reconciliation is done on, and what makes
        # a repeated send land once.
        "notes": f"Godown — {dispatch.from_warehouse.name} · "
                 f"{dispatch.dispatch_number} · {dispatch.notes}".strip(" ·"),
        "key": dispatch.dispatch_number,
    })
    receipt_id = (((result or {}).get("recordStockReceipt") or {})
                  .get("receipt") or {}).get("id")
    if not receipt_id:
        raise RuntimeError(((result or {}).get("recordStockReceipt") or {}).get("message")
                           or "The shop did not confirm the consignment.")
    return receipt_id


def _failed(dispatch, message):
    """
    Park it where a person will see it.

    Deliberately not re-sent on a timer. A call that timed out may already have
    landed, and the only safe next step is somebody checking the shop's
    goods-in log against this consignment number.
    """
    dispatch.status = RetailDispatch.Status.FAILED
    dispatch.last_error = message[:2000]
    dispatch.save(update_fields=["status", "last_error", "updated_at"])
    return dispatch


# urllib announces itself as Python-urllib, which anything sitting in front of
# the shop treats as a bot and refuses — their edge answered 403 to every call
# while the identical request from curl went through. So the warehouse says who
# it actually is, which is also what somebody reading their access log wants.
_AGENT = "SriWeddingsWarehouse/1.0 (+godown stock sync)"


def _post(channel, query, variables):
    """One HTTP call to the retail GraphQL endpoint."""
    body = json.dumps({"query": query, "variables": variables}).encode()
    request = urllib.request.Request(
        channel.api_url, data=body,
        headers={"Content-Type": "application/json", "User-Agent": _AGENT,
                 **_auth_header(channel)},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        # "The shop answered 400." is a dead end for whoever has to fix it —
        # their body says which argument they did not recognise.
        detail = ""
        try:
            said = json.loads(exc.read().decode())
            errors = said.get("errors") or []
            detail = errors[0].get("message", "") if errors else ""
        except Exception:  # noqa: BLE001 — a body we cannot read is not the error
            pass
        raise RuntimeError(
            f"The shop answered {exc.code}." + (f" {detail}" if detail else "")) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach the shop: {exc.reason}.") from exc

    if payload.get("errors"):
        raise RuntimeError(payload["errors"][0].get("message", "The shop refused it."))
    return payload.get("data") or {}


def _auth_header(channel):
    """How this warehouse proves who it is to the shop.

    A key when there is one: it is bound to that one subsite, it is turned off
    over there by flipping a row, and it costs no round trip. Otherwise the
    service login, which still works and is what the shop understood first.
    """
    if getattr(channel, "api_key", ""):
        return {"X-API-Key": channel.api_key}
    if not channel.service_username:
        return {}
    body = json.dumps({
        "query": "mutation T($u:String!,$p:String!){tokenAuth(username:$u,password:$p){token}}",
        "variables": {"u": channel.service_username, "p": channel.service_password},
    }).encode()
    request = urllib.request.Request(
        channel.api_url, data=body,
        headers={"Content-Type": "application/json", "User-Agent": _AGENT})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode())
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Could not sign in to the shop: {exc}") from exc
    token = ((payload.get("data") or {}).get("tokenAuth") or {}).get("token")
    if not token:
        raise RuntimeError("The shop rejected the warehouse's service login.")
    return {"Authorization": f"JWT {token}"}


# ── reading the shop ──────────────────────────────────────────────────────────
#
# Store ids and product ids are the shop's, not ours, and they differ between
# their test site and their real one. Typing them by hand is how a consignment
# ends up in the wrong shop or against the wrong garment, so both are fetched
# and matched instead.

_LIST_BUILDINGS = (
    "query B($company:Int!){listBuildings(companyId:$company,isActive:true)"
    "{id name location propertyType}}"
)

_LIST_PRODUCTS = (
    "query P($hms:Int!,$limit:Int){listProducts(hmsId:$hms,limit:$limit)"
    "{id name barcode isActive hasVariants "
    "variants{id sku barcode price isActive label options{name value} "
    "storeStocks{buildingId stockQuantity}}}}"
)

# The shop's catalogue gains the garment the first time one is sent to it. The
# barcode goes over unchanged, because that code is already printed on the tag
# hanging off the piece — minting a second one over there would mean the tag in
# the shop and the tag on the garment disagree, and a scan at the counter finds
# nothing.
# Our cost does not go over. It is the figure the shop floor is not meant to
# read, their wholesale price is a separate permission on their side, and the
# shop needs the selling price and the code — nothing else.
_CREATE_PRODUCT = (
    "mutation C($hms:Int!,$name:String!,$price:Float!,$barcode:String,"
    "$active:Boolean){"
    "createProduct(hmsId:$hms,name:$name,price:$price,barcode:$barcode,"
    "isActive:$active)"
    "{success message product{id name barcode}}}"
)


# A garment somebody added over there by hand often has no code on it at all.
# Linking to it is not enough — a scan at their counter still finds nothing —
# so ours is stamped on it. Only ever onto a blank: overwriting a code they
# chose would break whatever they printed it on.
_SET_BARCODE = (
    "mutation B($id:Int!,$barcode:String!){"
    "updateProduct(productId:$id,barcode:$barcode)"
    "{success message product{id barcode}}}"
)


def _shop_barcodes(products):
    """Their codes to what a dispatch can be sent against.

    A variant is the sellable thing where a product has them, the product
    itself where it does not. A code used twice over there is ambiguous and so
    is no use for matching — it is dropped rather than guessed at.
    """
    found, duplicates = {}, set()

    def offer(code, value):
        code = (code or "").strip()
        if not code:
            return
        if code in found and found[code] != value:
            duplicates.add(code)
            return
        found[code] = value

    for product in products:
        variants = product.get("variants") or []
        for variant in variants:
            offer(variant.get("barcode"), (int(product["id"]), int(variant["id"])))
        if not variants:
            offer(product.get("barcode"), (int(product["id"]), None))
    for code in duplicates:
        found.pop(code, None)
    return found


def _unbarcoded(products):
    """Their products carrying no code at all, by name — the ones a hand-made
    entry leaves behind, which a barcode can never match."""
    blank = {}
    for product in products:
        if (product.get("variants") or []):
            continue
        if (product.get("barcode") or "").strip():
            continue
        name = (product.get("name") or "").strip().lower()
        if name and name not in blank:
            blank[name] = int(product["id"])
    return blank


# A product the shop has just gained starts as "unlimited stock" at a store,
# and they refuse a delivery against that — rightly, because adding to an
# unlimited row would silently do nothing while looking like it worked. A
# garment counted in a godown is tracked stock by definition, so it is switched
# the moment it is created, at zero: the consignment that follows is what puts
# the first piece on their shelf.
_START_TRACKING = (
    "mutation T($p:Int!,$b:Int!){"
    "setProductStock(productId:$p,buildingId:$b,stockQuantity:0,inStock:true)"
    "{success message}}"
)


def _shop_name(product):
    """What the garment is called on their shelf.

    Colour and size are in the name because the shop sells the piece, not the
    style: two colours of one kurta are two things a customer chooses between.
    """
    parts = [
        (product.name or "").strip() or product.item_type.name,
        product.cloth_color.name if product.cloth_color_id else "",
        product.size or "",
    ]
    return " · ".join(p for p in parts if p)


def _shop_listing_name(product):
    """The listing a garment belongs to — the style and its colour.

    The size is deliberately left out: it is what a customer picks on the
    listing, so one listing with sizes beats one listing per size. Colour stays
    in the name rather than becoming a second thing to pick, because the shop
    hangs its photographs off the product and not the variant, so two colours
    sharing a listing would share one photograph.
    """
    parts = [
        (product.name or "").strip() or product.item_type.name,
        product.cloth_color.name if product.cloth_color_id else "",
    ]
    return " · ".join(p for p in parts if p)


def ensure_shop_product(*, user, product, channel=None, post=None, catalogue=None,
                        blanks=None, building_id=None):
    """The garment exists over there, under the barcode on its own tag.

    Three steps, in the order that cannot create a duplicate: the link we
    already hold, then their catalogue matched on the barcode, and only then
    creating it. The middle step is what stops a second row appearing over
    there for a garment somebody had already added by hand.
    """
    channel = channel or _require_channel()
    post = post or _post

    link = RetailProductLink.objects.filter(finished_product=product).first()
    if link:
        return link

    listing = None
    if catalogue is None:
        data = post(channel, _LIST_PRODUCTS, {"hms": channel.subsite_id, "limit": 2000})
        listing = data.get("listProducts") or []
        catalogue = _shop_barcodes(listing)

    codes = [product.barcode, *product.past_codes()]
    match = next((catalogue[c] for c in codes if c in catalogue), None)
    if match:
        product_id, variant_id = match
        return RetailProductLink.objects.create(
            finished_product=product, product_id=product_id,
            variant_id=variant_id, linked_by=user)

    # The same garment already over there under no code — the usual result of
    # somebody adding it by hand. Stamp ours on it rather than creating a
    # second row, so the one code works on both counters.
    if blanks is None and listing is not None:
        blanks = _unbarcoded(listing)
    existing_id = (blanks or {}).get(_shop_name(product).strip().lower())
    if existing_id:
        post(channel, _SET_BARCODE, {"id": existing_id, "barcode": product.barcode})
        return RetailProductLink.objects.create(
            finished_product=product, product_id=existing_id,
            variant_id=None, linked_by=user)

    result = post(channel, _CREATE_PRODUCT, {
        "hms": channel.subsite_id,
        "name": _shop_name(product),
        "price": float(product.sale_price or 0),
        "barcode": product.barcode,
        "active": True,
    })
    payload = (result or {}).get("createProduct") or {}
    created = payload.get("product") or {}
    if not created.get("id"):
        raise RuntimeError(
            payload.get("message") or f"The shop would not add {product.sku}.")
    product_id = int(created["id"])
    if building_id:
        post(channel, _START_TRACKING, {"p": product_id, "b": building_id})
    return RetailProductLink.objects.create(
        finished_product=product, product_id=product_id,
        variant_id=None, linked_by=user)


def pull_stores(*, user, _transport=None):
    """
    Fetch the shop's stores and keep our list in step with theirs.

    A store that disappears over there is deactivated rather than deleted:
    consignments already sent to it still have to name where they went.
    """
    require_role(user, *_ADMIN)
    channel = _require_channel()
    post = _transport or _post

    data = post(channel, _LIST_BUILDINGS, {"company": channel.subsite_id})
    buildings = data.get("listBuildings") or []

    seen = []
    for building in buildings:
        building_id = int(building["id"])
        seen.append(building_id)
        store, created = RetailStore.objects.get_or_create(
            channel=channel, building_id=building_id,
            defaults={"name": building.get("name") or f"Store {building_id}"},
        )
        if not created:
            store.name = building.get("name") or store.name
            store.active = True
            store.save(update_fields=["name", "active"])

    RetailStore.objects.filter(channel=channel).exclude(building_id__in=seen).update(active=False)
    return RetailStore.objects.filter(channel=channel)


def pull_catalogue(*, user, _transport=None, limit=2000):
    """
    Match our finished products to the shop's catalogue by barcode.

    Their variants carry a barcode of their own, and ours are unique — so where
    the two agree there is nothing to decide and the link is made. Anything
    left over is reported, not guessed: a wrong link sends the right garment
    against the wrong product, and nobody finds out until the stock is counted.

    Returns (linked, unmatched) — what it settled, and what still needs a person.
    """
    require_role(user, *_MANAGE)
    channel = _require_channel()
    post = _transport or _post

    data = post(channel, _LIST_PRODUCTS, {"hms": channel.subsite_id, "limit": limit})
    products = data.get("listProducts") or []

    # Their barcode -> what to link to. A barcode they have used twice is
    # ambiguous and therefore useless for matching, so it is dropped.
    by_barcode = {}
    duplicates = set()
    for product in products:
        for variant in (product.get("variants") or []):
            code = (variant.get("barcode") or "").strip()
            if not code:
                continue
            if code in by_barcode:
                duplicates.add(code)
                continue
            by_barcode[code] = (int(product["id"]), int(variant["id"]))
    for code in duplicates:
        by_barcode.pop(code, None)

    from warehouse.permissions import accessible_warehouses

    ours = (FinishedProduct.objects
            .filter(warehouse__in=accessible_warehouses(user), retail_link__isnull=True)
            .select_related("item_type"))

    linked, unmatched = [], []
    with transaction.atomic():
        for product in ours:
            # A reprice retires a code without killing it, so an older tag that
            # is still on their shelf is just as good a match as the current one.
            match = next(
                (by_barcode[c] for c in [product.barcode, *product.past_codes()]
                 if c in by_barcode),
                None,
            )
            if not match:
                unmatched.append(product)
                continue
            product_id, variant_id = match
            RetailProductLink.objects.create(
                finished_product=product, product_id=product_id,
                variant_id=variant_id, linked_by=user,
            )
            linked.append(product)
    return linked, unmatched


def browse_catalogue(*, user, search="", _transport=None, limit=200):
    """The shop's catalogue as a list to pick from, for the ones that need a person."""
    require_role(user, *_MANAGE)
    channel = _require_channel()
    post = _transport or _post

    data = post(channel, _LIST_PRODUCTS, {"hms": channel.subsite_id, "limit": limit})
    term = (search or "").strip().lower()
    rows = []
    for product in (data.get("listProducts") or []):
        if product.get("isActive") is False:
            continue
        if term and term not in (product.get("name") or "").lower():
            continue
        variants = [v for v in (product.get("variants") or []) if v.get("isActive") is not False]
        if variants:
            rows.extend({
                "product_id": int(product["id"]),
                "variant_id": int(v["id"]),
                "label": f"{product.get('name')} — {v.get('label') or v.get('sku') or v['id']}",
                "barcode": v.get("barcode") or "",
            } for v in variants)
        else:
            rows.append({
                "product_id": int(product["id"]), "variant_id": None,
                "label": product.get("name") or f"Product {product['id']}",
                "barcode": "",
            })
    return rows


# ── resolving the subsite ─────────────────────────────────────────────────────

_LIST_HMS = "query H{listHms(isActive:true){id hmsName hmsDisplayName}}"


def resolve_subsite(*, user, subsite_name, api_url, service_username=None,
                    service_password=None, api_key=None, _transport=None):
    """
    Set the shop up from its handle alone.

    The handle is stable — this warehouse belongs to one shop and always will.
    The numeric id is not: the same shop is a different number on their test
    site and their real one, and a mistyped one points a whole warehouse at
    somebody else's business. So the id is looked up, never typed.
    """
    require_role(user, *_ADMIN)
    handle = (subsite_name or "").strip().lower()
    if not handle:
        raise GraphQLError("Which shop? Give its handle, e.g. sriweddings.")

    # A throwaway channel so the call can be made before anything is saved:
    # the credentials have to be proved good before they are stored.
    probe = RetailChannel(subsite_id=0, subsite_name=handle, api_url=(api_url or "").strip(),
                          service_username=(service_username or "").strip(),
                          service_password=service_password or "",
                          api_key=(api_key or "").strip())
    if not probe.api_key and not probe.service_username:
        existing = get_channel()
        if existing:
            probe.api_key = existing.api_key
            probe.service_username = existing.service_username
            probe.service_password = probe.service_password or existing.service_password

    post = _transport or _post
    sites = (post(probe, _LIST_HMS, {}) or {}).get("listHms") or []
    match = next((s for s in sites if (s.get("hmsName") or "").lower() == handle), None)
    if not match:
        known = ", ".join(sorted((s.get("hmsName") or "") for s in sites)) or "none"
        raise GraphQLError(
            f"That login cannot see a shop called '{handle}'. It can see: {known}. "
            f"Check the handle, or that the service account belongs to the right shop."
        )

    return configure_channel(
        user=user, subsite_id=int(match["id"]), subsite_name=match.get("hmsName") or handle,
        api_url=api_url, service_username=service_username,
        service_password=service_password, api_key=api_key, active=True,
    )


# ── goods coming back ─────────────────────────────────────────────────────────

def create_return(*, user, store_id, warehouse_id, lines, reason="UNSOLD",
                  restock=True, received_date=None, notes=""):
    """
    Take goods back from the shop.

    Our side of this is unambiguous — the garments are in this building again,
    so the godown count goes up (unless they came back unsellable). Their side
    is not ours to write: the only way to lower a count over there is to set it
    to an absolute number, and a number read a moment ago is already stale if
    their till sold one in between. Writing it back would quietly erase that
    sale. So the return is recorded here and shows up as a difference in the
    reconciliation until their own count catches up.
    """
    require_role(user, *_MANAGE)
    channel = _require_channel()
    warehouse = get_warehouse(user, warehouse_id)

    try:
        store = RetailStore.objects.get(pk=store_id, channel=channel)
    except RetailStore.DoesNotExist as exc:
        raise GraphQLError("That store is not one this warehouse deals with.") from exc

    if not lines:
        raise GraphQLError("What came back?")

    with transaction.atomic():
        retail_return = RetailReturn.objects.create(
            store=store, to_warehouse=warehouse, reason=(reason or "UNSOLD").upper(),
            restock=restock, received_date=received_date or timezone.now().date(),
            notes=(notes or "").strip(), received_by=user,
        )
        seen = set()
        for line in lines:
            product = get_scoped(user, FinishedProduct, line["finished_product_id"])
            if product.pk in seen:
                raise GraphQLError(f"{product.sku} is listed twice on this return.")
            seen.add(product.pk)
            quantity = int(line.get("quantity") or 0)
            if quantity <= 0:
                raise GraphQLError(f"How many of {product.sku} came back?")
            RetailReturnItem.objects.create(
                retail_return=retail_return, finished_product=product, quantity=quantity)

            if restock:
                locked = FinishedProduct.objects.select_for_update().get(pk=product.pk)
                locked.quantity += quantity
                locked.save(update_fields=["quantity", "updated_at"])
    return retail_return


# ── reconciliation ────────────────────────────────────────────────────────────

def reconcile(*, user, store_id, _transport=None):
    """
    What we sent a shop, against what the shop says it has.

    Two systems holding the same stock always drift, and the only question is
    whether anybody finds out. The difference is not an accusation — sales,
    their own goods-in from elsewhere, and returns still in a van all show up
    here — it is a list of the rows worth asking about.
    """
    require_role(user, *_MANAGE)
    channel = _require_channel()
    post = _transport or _post

    try:
        store = RetailStore.objects.get(pk=store_id, channel=channel)
    except RetailStore.DoesNotExist as exc:
        raise GraphQLError("That store is not one this warehouse ships to.") from exc

    # Only landed consignments count. One still in a van has not arrived, and
    # counting it would report a shortfall that is simply a lorry in traffic.
    sent = {}
    for item in (RetailDispatchItem.objects
                 .filter(dispatch__store=store,
                         dispatch__status=RetailDispatch.Status.ACKNOWLEDGED)
                 .select_related("finished_product")):
        sent.setdefault(item.finished_product_id, {"product": item.finished_product, "sent": 0})
        sent[item.finished_product_id]["sent"] += item.quantity

    returned = {}
    for item in (RetailReturnItem.objects
                 .filter(retail_return__store=store)
                 .select_related("finished_product")):
        returned[item.finished_product_id] = returned.get(item.finished_product_id, 0) + item.quantity

    data = post(channel, _LIST_PRODUCTS, {"hms": channel.subsite_id, "limit": 2000})
    on_hand = {}
    for product in (data.get("listProducts") or []):
        for variant in (product.get("variants") or []):
            for stock in (variant.get("storeStocks") or []):
                if int(stock.get("buildingId") or 0) == store.building_id:
                    on_hand[(int(product["id"]), int(variant["id"]))] = stock.get("stockQuantity")

    rows = []
    for product_id, entry in sent.items():
        link = RetailProductLink.objects.filter(finished_product_id=product_id).first()
        shop_has = on_hand.get((link.product_id, link.variant_id)) if link else None
        net_sent = entry["sent"] - returned.get(product_id, 0)
        rows.append({
            "finished_product": entry["product"],
            "sent": entry["sent"],
            "returned": returned.get(product_id, 0),
            "net_sent": net_sent,
            # None means the shop tracks this one as unlimited, or we cannot
            # see it — an unknown, which is not the same as a zero.
            "shop_has": shop_has,
            "difference": None if shop_has is None else shop_has - net_sent,
        })
    rows.sort(key=lambda r: (r["difference"] is None, abs(r["difference"] or 0)), reverse=True)
    return rows
