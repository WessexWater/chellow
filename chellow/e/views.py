import csv
import os
import threading
from collections import defaultdict
from datetime import datetime as Datetime
from decimal import Decimal
from io import BytesIO, StringIO
from itertools import chain


from dateutil.relativedelta import relativedelta

from flask import (
    Blueprint,
    Response,
    flash,
    g,
    make_response,
    redirect,
    render_template as rtemplate,
    request,
)
from sqlalchemy import (
    Float,
    Integer,
    case,
    cast,
    delete,
    false,
    func,
    null,
    or_,
    select,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased, joinedload


from werkzeug.exceptions import BadRequest

from zish import ZishException, dumps, loads

import chellow.e.dno_rate_parser
import chellow.e.lccc
import chellow.e.neso
import chellow.testing
from chellow.e.computer import SupplySource, contract_func, forecast_date
from chellow.e.duos import CA_EMAIL_ADDRESSES
from chellow.e.elexon import ELEXON_PORTAL_SCRIPTING_KEY_KEY
from chellow.e.energy_management import totals_runner
from chellow.e.glossary import glossary_elements, glossary_intro, glossary_terms
from chellow.e.issues import make_issue_bundle, make_issue_bundles
from chellow.models import (
    Batch,
    BatchFile,
    Bill,
    BillType,
    CHANNEL_TYPES,
    Ca,
    Channel,
    ClockInterval,
    Comm,
    Contract,
    Cop,
    DC_MARKET_ROLE_CODES,
    DtcMeterType,
    Element,
    EnergisationStatus,
    Era,
    GeneratorType,
    GspGroup,
    HhDatum,
    Issue,
    IssueEntry,
    Laf,
    Llfc,
    MOP_MARKET_ROLE_CODES,
    MarketRole,
    MarketSegment,
    MeasurementRequirement,
    MeterPaymentType,
    MeterType,
    Mtc,
    MtcLlfc,
    MtcLlfcSsc,
    MtcLlfcSscPc,
    MtcParticipant,
    MtcSsc,
    Participant,
    Party,
    Pc,
    RateScript,
    ReadType,
    RegisterRead,
    Report,
    ReportRun,
    ReportRunRow,
    Site,
    SiteEra,
    Snag,
    Source,
    Ssc,
    Supply,
    Tpr,
    User,
    UserRole,
    VoltageLevel,
)
from chellow.utils import (
    HH,
    c_months_u,
    csv_make_val,
    ct_datetime,
    ct_datetime_now,
    date_format,
    hh_after,
    hh_max,
    hh_min,
    hh_range,
    parse_date,
    parse_mpan_core,
    req_bool,
    req_checkbox,
    req_date,
    req_decimal,
    req_file,
    req_hh_date,
    req_int,
    req_int_none,
    req_json,
    req_markdown,
    req_str,
    req_zish,
    to_ct,
    to_utc,
    utc_datetime,
    utc_datetime_now,
)
from chellow.views import (
    hx_redirect as chx_redirect,
    requires_editor,
)


def chellow_redirect(path, code=None):
    return redirect(f"/e{path}", code)


def hx_redirect(path, code=None):
    return chx_redirect(f"/e{path}", code)


e = Blueprint("e", __name__, template_folder="templates", url_prefix="/e")


def render_template(tname, **kwargs):
    return rtemplate(f"e/{tname}", **kwargs)


@e.route("/asset_comparison")
def asset_comparison_get():
    config_contract = Contract.get_non_core_by_name(g.sess, "configuration")
    props = config_contract.make_properties()
    description = props.get("asset_comparison", "")
    return render_template("asset_comparison.html", description=description)


@e.route("/dashboard", methods=["GET"])
def dashboard():
    return render_template("dashboard.html")


@e.route("/dashboard/ecoes", methods=["GET"])
def dashboard_ecoes():
    ecoes_runs = g.sess.scalars(
        select(ReportRun)
        .where(
            ReportRun.name == "ecoes_comparison",
            ReportRun.state == "finished",
            ReportRun.data["keep"].as_boolean() == true(),
        )
        .order_by(ReportRun.date_created)
    ).all()
    return render_template("dashboard_ecoes.html", ecoes_runs=ecoes_runs)


@e.route("/dashboard/rolling_year", methods=["GET"])
def dashboard_rolling_year():
    run = g.sess.scalars(
        select(ReportRun)
        .where(
            ReportRun.name == "monthly_duration",
            ReportRun.state == "finished",
            ReportRun.data["scenario"]["name"].astext == "rolling_year",
        )
        .order_by(ReportRun.date_created.desc())
    ).first()

    org_rows = g.sess.scalars(
        select(ReportRunRow)
        .where(ReportRunRow.report_run == run, ReportRunRow.tab == "org")
        .order_by(ReportRunRow.data["values"]["month"])
    ).all()

    site_rows = g.sess.scalars(
        select(ReportRunRow)
        .where(
            ReportRunRow.report_run == run,
            ReportRunRow.tab == "site",
        )
        .order_by(ReportRunRow.data["values"]["site-name"])
    ).all()

    site_set = {
        (r.data["values"]["site-name"], r.data["values"]["site-id"]) for r in site_rows
    }
    site_pairs = sorted(site_set)

    return render_template(
        "dashboard_rolling_year.html", run=run, org_rows=org_rows, site_pairs=site_pairs
    )


@e.route("/eras/<int:era_id>/attach_ca")
def era_ca_attach_get(era_id):
    is_import = req_bool("is_import")
    era = Era.get_by_id(g.sess, era_id)
    cas_q = select(Ca).where(
        or_(Ca.finish_date == null(), Ca.finish_date >= era.start_date)
    )
    if era.finish_date is not None:
        cas_q = cas_q.where(Ca.start_date <= era.finish_date)
    cas = g.sess.scalars(cas_q).all()

    return render_template("era_ca_attach.html", era=era, cas=cas, is_import=is_import)


@e.route("/eras/<int:era_id>/attach_ca", methods=["POST"])
def era_ca_attach_post(era_id):
    era = Era.get_by_id(g.sess, era_id)
    is_import = req_bool("is_import")
    if "create" in request.values:
        start_date = req_hh_date("start")
        is_ended = req_checkbox("is_ended")
        finish_date = req_hh_date("finish") if is_ended else None
        title = req_str("title")
        props = {"title": title}
        ca = Ca.insert(g.sess, start_date, finish_date, props)
        if is_import:
            era.imp_ca = ca
        else:
            era.exp_ca = ca
        g.sess.commit()
        return chellow_redirect(f"/cas/{ca.id}", 303)
    else:
        ca_id = req_int("ca_id")
        ca = Ca.get_by_id(g.sess, ca_id)
        if is_import:
            era.imp_ca = ca
        else:
            era.exp_ca = ca
        g.sess.commit()
        return chellow_redirect(f"/supplies/{era.supply.id}", 303)


@e.route("/cas")
def cas_get():
    cas = g.sess.scalars(select(Ca).order_by(Ca.start_date.desc()))
    return render_template("cas.html", cas=cas)


@e.route("/cas/<int:ca_id>")
def ca_get(ca_id):
    ca = Ca.get_by_id(g.sess, ca_id)
    elements = {}
    for elname, sup_id in ca.properties.get("elements", {}).items():
        elements[elname] = None if sup_id is None else Supply.get_by_id(g.sess, sup_id)
    eras = g.sess.scalars(
        select(Era)
        .where(or_(Era.imp_ca == ca, Era.exp_ca == ca))
        .order_by(Era.supply_id, Era.start_date.desc())
    )
    return render_template("ca.html", ca=ca, eras=eras, elements=elements)


@e.route("/cas/<int:ca_id>/edit")
def ca_edit_get(ca_id):
    ca = Ca.get_by_id(g.sess, ca_id)
    return render_template("ca_edit.html", ca=ca)


@e.route("/cas/<int:ca_id>/edit", methods=["DELETE"])
def ca_edit_delete(ca_id):
    try:
        ca = Ca.get_by_id(g.sess, ca_id)
        ca.delete(g.sess)
        g.sess.commit()
        return hx_redirect("/cas", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return make_response(render_template("ca_edit.html", ca=ca), 400)


@e.route("/cas/<int:ca_id>/edit", methods=["POST"])
def ca_edit_post(ca_id):
    ca = Ca.get_by_id(g.sess, ca_id)
    props = ca.properties
    try:
        start_date = req_hh_date("start")
        is_ended = req_checkbox("is_ended")
        finish_date = req_hh_date("finish") if is_ended else None
        props_elements = req_json("properties_elements")
        url = req_str("url")
        title = req_str("title")
        for _, sup_id in props_elements.items():
            if sup_id is not None:
                Supply.get_by_id(g.sess, sup_id)  # Check exists
        props["elements"] = props_elements
        props["url"] = url
        props["title"] = title
        ca.update(start_date, finish_date)
        ca.update_properties(props)
        g.sess.commit()
        return chellow_redirect(f"/cas/{ca.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("ca_edit.html", ca=ca), 400)


@e.route("/csv_sites_triad")
def csv_sites_triad_get():
    now = Datetime.utcnow()
    if now.month < 3:
        now -= relativedelta(years=1)
    return render_template("csv_sites_triad.html", year=now.year)


@e.route("/csv_sites_hh_data")
def csv_sites_hh_data_get():
    now = Datetime.utcnow()
    start_date = Datetime(now.year, now.month, 1) - relativedelta(months=1)
    finish_date = Datetime(now.year, now.month, 1) - HH
    return render_template(
        "csv_sites_hh_data.html", start_date=start_date, finish_date=finish_date
    )


@e.route("/csv_supplies_triad")
def csv_supplies_triad_get():
    now = Datetime.utcnow()
    return render_template("csv_supplies_triad.html", year=now.year - 1)


@e.route("/csv_register_reads")
def csv_register_reads_get():
    init = Datetime.utcnow()
    init = Datetime(init.year, init.month, 1) - relativedelta(months=1)
    return render_template("csv_register_reads.html", init=init)


@e.route("/csv_supplies_hh_data")
def csv_supplies_hh_data_get():
    now = Datetime.utcnow()
    start_date = Datetime(now.year, now.month, 1) - relativedelta(months=1)
    finish_date = Datetime(now.year, now.month, 1) - HH
    return render_template(
        "csv_supplies_hh_data.html", start_date=start_date, finish_date=finish_date
    )


@e.route("/csv_supplies_snapshot")
def csv_supplies_snapshot_get():
    now = utc_datetime_now()
    return render_template(
        "csv_supplies_snapshot.html",
        default_timestamp=utc_datetime(now.year, now.month, now.day),
    )


@e.route("/csv_bills")
def csv_bills_get():
    init = Datetime.utcnow()
    init = Datetime(init.year, init.month, 1) - relativedelta(months=1)
    return render_template("csv_bills.html", init=init)


@e.route("/eras/<int:era_id>/add_channel")
def channel_add_get(era_id):
    channel_sets = {True: set(CHANNEL_TYPES), False: set(CHANNEL_TYPES)}
    era = Era.get_by_id(g.sess, era_id)
    channels = g.sess.scalars(
        select(Channel)
        .where(Channel.era == era)
        .order_by(Channel.imp_related, Channel.channel_type)
    ).all()
    for channel in channels:
        channel_sets[channel.imp_related].remove(channel.channel_type)
    add_channels = [
        {"imp_related": imp_related, "channel_type": channel_type}
        for imp_related, channel_set in channel_sets.items()
        for channel_type in CHANNEL_TYPES
        if channel_type in channel_set
    ]

    return render_template(
        "channel_add.html", era=era, channels=channels, add_channels=add_channels
    )


@e.route("/eras/<int:era_id>/add_channel", methods=["POST"])
def channel_add_post(era_id):
    try:
        imp_related = req_bool("imp_related")
        channel_type = req_str("channel_type")
        era = Era.get_by_id(g.sess, era_id)
        channel = era.insert_channel(g.sess, imp_related, channel_type)
        g.sess.commit()
        return chellow_redirect(f"/channels/{channel.id}", 303)
    except BadRequest as e:
        flash(e.description)
        channels = (
            g.sess.query(Channel)
            .filter(Channel.era == era)
            .order_by(Channel.imp_related, Channel.channel_type)
        )
        return render_template("channel_add.html", era=era, channels=channels)


@e.route("/channels/<int:channel_id>")
def channel_get(channel_id):
    channel = Channel.get_by_id(g.sess, channel_id)
    page = req_int("page") if "page" in request.values else 0
    page_size = 3000
    prev_page = None if page == 0 else page - 1
    hh_data = (
        g.sess.query(HhDatum)
        .filter(HhDatum.channel == channel)
        .order_by(HhDatum.start_date)
        .offset(page * page_size)
        .limit(page_size)
    )
    if (
        g.sess.query(HhDatum)
        .filter(HhDatum.channel == channel)
        .order_by(HhDatum.start_date)
        .offset((page + 1) * page_size)
        .limit(page_size)
        .count()
        > 0
    ):
        next_page = page + 1
    else:
        next_page = None
    snags = g.sess.query(Snag).filter(Snag.channel == channel).order_by(Snag.start_date)
    return render_template(
        "channel.html",
        channel=channel,
        hh_data=hh_data,
        snags=snags,
        prev_page=prev_page,
        this_page=page,
        next_page=next_page,
    )


@e.route("/channels/<int:channel_id>/edit")
def channel_edit_get(channel_id):
    channel = Channel.get_by_id(g.sess, channel_id)
    now = utc_datetime_now()
    return render_template("channel_edit.html", channel=channel, now=now)


@e.route("/channels/<int:channel_id>/edit", methods=["DELETE"])
def channel_edit_delete(channel_id):
    try:
        channel = Channel.get_by_id(g.sess, channel_id)
        supply_id = channel.era.supply.id
        channel.era.delete_channel(g.sess, channel.imp_related, channel.channel_type)
        g.sess.commit()
        return hx_redirect(f"/supplies/{supply_id}", 303)
    except BadRequest as e:
        flash(e.description)
        now = utc_datetime_now()
        return render_template("channel_edit.html", channel=channel, now=now)


@e.route("/channels/<int:channel_id>/edit", methods=["POST"])
def channel_edit_post(channel_id):
    try:
        channel = Channel.get_by_id(g.sess, channel_id)
        if "delete_data" in request.values:
            start_date = req_hh_date("start")
            finish_date = req_hh_date("finish")
            channel.delete_data(g.sess, start_date, finish_date)
            g.sess.commit()
            flash("Data successfully deleted.")
            return chellow_redirect(f"/channels/{channel_id}/edit", 303)
        elif "insert" in request.values:
            start_date = req_hh_date("start")
            value = req_decimal("value")
            status = req_str("status")
            if start_date < channel.era.start_date:
                raise BadRequest("The start date is before the start of this era.")
            if hh_after(start_date, channel.era.finish_date):
                raise BadRequest("The finish date is after the end of this era.")
            hh_datum = (
                g.sess.query(HhDatum)
                .filter(HhDatum.channel == channel, HhDatum.start_date == start_date)
                .first()
            )
            if hh_datum is not None:
                raise BadRequest(
                    "There's already a datum in this channel at this time."
                )
            if channel.imp_related:
                mpan_core = channel.era.imp_mpan_core
            else:
                mpan_core = channel.era.exp_mpan_core
            HhDatum.insert(
                g.sess,
                [
                    {
                        "start_date": start_date,
                        "value": value,
                        "status": status,
                        "mpan_core": mpan_core,
                        "channel_type": channel.channel_type,
                    }
                ],
            )
            g.sess.commit()
            return chellow_redirect(f"/channels/{channel_id}", 303)
    except BadRequest as e:
        flash(e.description)
        now = utc_datetime_now()
        return render_template("channel_edit.html", channel=channel, now=now)


@e.route("/channel_snags")
def channel_snags_get():
    contract_id = req_int_none("dc_contract_id")
    if contract_id is None:
        contract = None
    else:
        contract = Contract.get_dc_by_id(g.sess, contract_id)
    comms = g.sess.scalars(select(Comm).order_by(Comm.code))
    return render_template("channel_snags.html", contract=contract, comms=comms)


@e.route("/channel_snags/<int:snag_id>")
def channel_snag_get(snag_id):
    snag = Snag.get_by_id(g.sess, snag_id)
    return render_template("channel_snag.html", snag=snag)


@e.route("/channel_snags/<int:snag_id>/edit")
def channel_snag_edit_get(snag_id):
    snag = Snag.get_by_id(g.sess, snag_id)
    return render_template("channel_snag_edit.html", snag=snag)


@e.route("/channel_snags/<int:snag_id>/edit", methods=["POST"])
def channel_snag_edit_post(snag_id):
    try:
        ignore = req_checkbox("ignore")
        snag = Snag.get_by_id(g.sess, snag_id)
        snag.set_is_ignored(ignore)
        g.sess.commit()
        return chellow_redirect(f"/channel_snags/{snag.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return make_response(render_template("channel_snag_edit.html", snag=snag), 400)


@e.route("/comms")
def comms_get():
    comms = g.sess.execute(select(Comm).order_by(Comm.code)).scalars()
    return render_template("comms.html", comms=comms)


@e.route("/comms/<int:comm_id>")
def comm_get(comm_id):
    comm = Comm.get_by_id(g.sess, comm_id)
    return render_template("comm.html", comm=comm)


@e.route("/cops")
def cops_get():
    cops = g.sess.query(Cop).order_by(Cop.code)
    return render_template("cops.html", cops=cops)


@e.route("/cops/<int:cop_id>")
def cop_get(cop_id):
    cop = Cop.get_by_id(g.sess, cop_id)
    return render_template("cop.html", cop=cop)


@e.route("/dc_contracts/<int:contract_id>/auto_importer")
def dc_auto_importer_get(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    task = chellow.e.hh_importer.get_hh_import_task(contract)
    return render_template("dc_auto_importer.html", contract=contract, task=task)


@e.route("/dc_contracts/<int:contract_id>/auto_importer", methods=["POST"])
def dc_auto_importer_post(contract_id):
    try:
        contract = Contract.get_dc_by_id(g.sess, contract_id)
        task = chellow.e.hh_importer.get_hh_import_task(contract)
        task.go()
        return chellow_redirect(f"/dc_contracts/{contract.id}/auto_importer", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("dc_auto_importer.html", contract=contract, task=task), 400
        )


@e.route("/dc_contracts/<int:contract_id>/batches")
def dc_batches_get(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    batches = g.sess.execute(
        select(
            Batch,
            func.count(Bill.id),
            func.coalesce(func.sum(Bill.net), 0),
            func.coalesce(func.sum(Bill.vat), 0),
            func.coalesce(func.sum(Bill.gross), 0),
        )
        .join(Bill, isouter=True)
        .where(Batch.contract == contract)
        .group_by(Batch.id)
        .order_by(Batch.reference.desc())
    )
    return render_template("dc_batches.html", contract=contract, batches=batches)


@e.route("/dc_contracts/<int:contract_id>/batches/edit")
def dc_batches_edit_get(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    return render_template("dc_batches_edit.html", contract=contract)


@e.route("/dc_contracts/<int:contract_id>/batches/edit", methods=["POST"])
def dc_batches_edit_post(contract_id):
    try:
        contract = Contract.get_dc_by_id(g.sess, contract_id)
        for batch in g.sess.scalars(select(Batch).where(Batch.contract == contract)):
            if len(batch.files) > 0:
                g.sess.execute(delete(Bill).where(Bill.batch == batch))
                g.sess.commit()
        import_id = chellow.e.bill_importer.start_bill_import_contract(contract)
        return hx_redirect(f"/dc_bill_imports/{import_id}")
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("dc_batches_edit.html", contract=contract),
            400,
        )


@e.route("/dc_batches/<int:batch_id>")
def dc_batch_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    bills = g.sess.scalars(
        select(Bill).where(Bill.batch == batch).order_by(Bill.reference)
    ).all()

    config_contract = Contract.get_non_core_by_name(g.sess, "configuration")
    properties = config_contract.make_properties()
    importer_ids = sorted(
        chellow.e.bill_importer.get_bill_import_ids(batch), reverse=True
    )
    report_runs = g.sess.scalars(
        select(ReportRun)
        .where(
            ReportRun.state == "finished",
            ReportRun.title == f"_batch_{batch.reference}",
        )
        .order_by(ReportRun.date_created.desc())
    )
    batch_reports = []
    for report_id in properties.get("batch_reports", []):
        batch_reports.append(Report.get_by_id(g.sess, report_id))
    return render_template(
        "dc_batch.html",
        batch=batch,
        bills=bills,
        importer_ids=importer_ids,
        batch_reports=batch_reports,
        report_runs=report_runs,
    )


@e.route("/dc_batches/<int:batch_id>/csv")
def dc_batch_csv_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    si = StringIO()
    cw = csv.writer(si)
    cw.writerow(
        [
            "HHDC Contract",
            "Batch Reference",
            "Bill Reference",
            "Account",
            "Issued",
            "From",
            "To",
            "kWh",
            "Net",
            "VAT",
            "Gross",
            "Type",
        ]
    )
    for bill in (
        g.sess.query(Bill)
        .filter(Bill.batch == batch)
        .order_by(Bill.reference, Bill.start_date)
        .options(joinedload(Bill.bill_type))
    ):
        cw.writerow(
            [
                batch.contract.name,
                batch.reference,
                bill.reference,
                bill.account,
                date_format(bill.issue_date),
                date_format(bill.start_date),
                date_format(bill.finish_date),
                str(bill.kwh),
                str(bill.net),
                str(bill.vat),
                str(bill.gross),
                bill.bill_type.code,
            ]
        )

    output = make_response(si.getvalue())
    output.headers["Content-Disposition"] = 'attachment; filename="batch.csv"'
    output.headers["Content-type"] = "text/csv"
    return output


@e.route("/dc_batches/<int:batch_id>", methods=["POST"])
def dc_batch_post(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        if "import_bills" in request.values:
            import_id = chellow.e.bill_importer.start_bill_import(batch)
            return chellow_redirect(f"/dc_bill_imports/{import_id}", 303)
        elif "delete_bills" in request.values:
            g.sess.query(Bill).filter(Bill.batch == batch).delete(False)
            g.sess.commit()
            return chellow_redirect(f"/dc_batches/{batch.id}", 303)
        elif "delete_import_bills" in request.values:
            g.sess.query(Bill).filter(Bill.batch == batch).delete(False)
            g.sess.commit()
            import_id = chellow.e.bill_importer.start_bill_import(batch)
            return chellow_redirect(f"/dc_bill_imports/{import_id}", 303)
    except BadRequest as e:
        flash(e.description)
        importer_ids = sorted(
            chellow.e.bill_importer.get_bill_import_ids(batch), reverse=True
        )
        parser_names = chellow.e.bill_importer.find_parser_names()
        return make_response(
            render_template(
                "dc_batch.html",
                batch=batch,
                importer_ids=importer_ids,
                parser_names=parser_names,
            ),
            400,
        )


@e.route("/dc_contracts/<int:contract_id>/batches/add")
def dc_batch_add_get(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    batches = (
        g.sess.query(Batch)
        .filter(Batch.contract == contract)
        .order_by(Batch.reference.desc())
    )
    next_batch_reference, next_batch_description = contract.get_next_batch_details(
        g.sess
    )
    return render_template(
        "dc_batch_add.html",
        contract=contract,
        batches=batches,
        next_batch_reference=next_batch_reference,
        next_batch_description=next_batch_description,
    )


@e.route("/dc_contracts/<int:contract_id>/batches/add", methods=["POST"])
def dc_batch_add_post(contract_id):
    try:
        contract = Contract.get_dc_by_id(g.sess, contract_id)
        reference = req_str("reference")
        description = req_str("description")
        date_created = req_date("date_created", resolution="microsecond")

        batch = contract.insert_batch(g.sess, reference, description, date_created)
        g.sess.commit()
        return chellow_redirect(f"/dc_batches/{batch.id}", 303)
    except BadRequest as e:
        flash(e.description)
        batches = (
            g.sess.query(Batch)
            .filter(Batch.contract == contract)
            .order_by(Batch.reference.desc())
        )
        return make_response(
            render_template("dc_batch_add.html", contract=contract, batches=batches),
            400,
        )


@e.route("/dc_batches/<int:batch_id>/edit")
def dc_batch_edit_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    return render_template("dc_batch_edit.html", batch=batch)


@e.route("/dc_batches/<int:batch_id>/edit", methods=["DELETE"])
def dc_batch_edit_delete(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        contract = batch.contract
        batch.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/dc_contracts/{contract.id}/batches", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("dc_batch_edit.html", batch=batch), 400)


@e.route("/dc_batches/<int:batch_id>/edit", methods=["POST"])
def dc_batch_edit_post(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        if "delete_bills" in request.values:
            g.sess.execute(delete(Bill).where(Bill.batch == batch))
            g.sess.commit()
            flash("Bills successfully deleted.")
            return hx_redirect(f"/dc_batches/{batch.id}", 303)
        elif "import_bills" in request.values:
            import_id = chellow.e.bill_importer.start_bill_import(batch)
            return hx_redirect(f"/dc_bill_imports/{import_id}", 303)
        elif "delete_import_bills" in request.values:
            g.sess.execute(delete(Bill).where(Bill.batch == batch))
            g.sess.commit()
            import_id = chellow.e.bill_importer.start_bill_import(batch)
            return hx_redirect(f"/dc_bill_imports/{import_id}", 303)
        else:
            reference = req_str("reference")
            description = req_str("description")
            batch.update(g.sess, reference, description)
            g.sess.commit()
            return chellow_redirect(f"/dc_batches/{batch.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("dc_batch_edit.html", batch=batch), 400)


@e.route("/dc_batches/<int:batch_id>/upload_file")
def dc_batch_upload_file_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    parser_names = chellow.e.bill_importer.find_parser_names()
    bf = g.sess.scalars(
        select(BatchFile)
        .join(Batch)
        .where(Batch.contract == batch.contract)
        .order_by(BatchFile.upload_timestamp.desc())
    ).first()
    default_parser_name = bf.parser_name if bf is not None else None

    return render_template(
        "dc_batch_upload_file.html",
        batch=batch,
        parser_names=parser_names,
        default_parser_name=default_parser_name,
    )


@e.route("/dc_batches/<int:batch_id>/upload_file", methods=["POST"])
def dc_batch_upload_file_post(batch_id):
    batch = None
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        file_item = request.files["import_file"]
        parser_name = req_str("parser_name")

        batch_file = batch.insert_file(
            g.sess, file_item.filename, file_item.stream.read(), parser_name
        )
        g.sess.commit()
        return chellow_redirect(
            f"/dc_batches/{batch.id}#batch_file_{batch_file.id}", 303
        )
    except BadRequest as e:
        flash(e.description)
        parser_names = chellow.e.bill_importer.find_parser_names()
        return make_response(
            render_template(
                "dc_batch_upload_file.html", batch=batch, parser_names=parser_names
            ),
            400,
        )


@e.route("/dc_batch_files/<int:file_id>")
def dc_batch_file_get(file_id):
    batch_file = BatchFile.get_by_id(g.sess, file_id)
    importer_ids = sorted(
        chellow.e.bill_importer.get_bill_import_ids(batch_file), reverse=True
    )
    return render_template(
        "dc_batch_file.html", batch_file=batch_file, importer_ids=importer_ids
    )


@e.route("/dc_batch_files/<int:file_id>/download")
def dc_batch_file_download_get(file_id):
    batch_file = BatchFile.get_by_id(g.sess, file_id)

    output = make_response(batch_file.data)
    output.headers["Content-Disposition"] = (
        f'attachment; filename="{batch_file.filename}"'
    )
    output.headers["Content-type"] = "application/octet-stream"
    return output


@e.route("/dc_batch_files/<int:file_id>/edit")
def dc_batch_file_edit_get(file_id):
    batch_file = BatchFile.get_by_id(g.sess, file_id)
    parser_names = chellow.e.bill_importer.find_parser_names()
    return render_template(
        "dc_batch_file_edit.html", batch_file=batch_file, parser_names=parser_names
    )


@e.route("/dc_batch_files/<int:file_id>/edit", methods=["DELETE"])
def dc_batch_file_edit_delete(file_id):
    batch_file = None
    try:
        batch_file = BatchFile.get_by_id(g.sess, file_id)

        batch_id = batch_file.batch.id
        batch_file.delete(g.sess)
        g.sess.commit()
        flash("Deletion successful")
        return chellow_redirect(f"/dc_batches/{batch_id}", 303)

    except BadRequest as e:
        flash(e.description)
        parser_names = chellow.bill_importer.find_parser_names()
        return make_response(
            render_template(
                "dc_batch_file_edit.html",
                batch_file=batch_file,
                parser_names=parser_names,
            ),
            400,
        )


@e.route("/dc_batch_files/<int:file_id>/edit", methods=["POST"])
def dc_batch_file_edit_post(file_id):
    batch_file = None
    try:
        batch_file = BatchFile.get_by_id(g.sess, file_id)

        parser_name = req_str("parser_name")
        batch_file.update(parser_name)
        g.sess.commit()
        flash("Update successful")
        return chellow_redirect(f"/dc_batch_files/{batch_file.id}", 303)

    except BadRequest as e:
        flash(e.description)
        parser_names = chellow.bill_importer.find_parser_names()
        return make_response(
            render_template(
                "dc_batch_file_edit.html",
                batch_file=batch_file,
                parser_names=parser_names,
            ),
            400,
        )


@e.route("/dc_batches/<int:batch_id>/add_bill")
def dc_bill_add_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    bill_types = g.sess.query(BillType).order_by(BillType.code)
    bills = g.sess.query(Bill).filter(Bill.batch == batch).order_by(Bill.start_date)
    return render_template(
        "dc_bill_add.html", batch=batch, bill_types=bill_types, bills=bills
    )


@e.route("/dc_batches/<int:batch_id>/add_bill", methods=["POST"])
def dc_bill_add_post(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        mpan_core = req_str("mpan_core")
        mpan_core = parse_mpan_core(mpan_core)
        account = req_str("account")
        reference = req_str("reference")
        issue_date = req_date("issue")
        start_date = req_hh_date("start")
        finish_date = req_hh_date("finish")
        kwh = req_decimal("kwh")
        net = req_decimal("net")
        vat = req_decimal("vat")
        gross = req_decimal("gross")
        bill_type_id = req_int("bill_type_id")
        bill_type = BillType.get_by_id(g.sess, bill_type_id)
        breakdown_str = req_str("breakdown")

        breakdown = loads(breakdown_str)
        bill_type = BillType.get_by_id(g.sess, bill_type_id)
        bill = batch.insert_bill(
            g.sess,
            account,
            reference,
            issue_date,
            start_date,
            finish_date,
            kwh,
            net,
            vat,
            gross,
            bill_type,
            breakdown,
            Supply.get_by_mpan_core(g.sess, mpan_core),
        )
        g.sess.commit()
        return chellow_redirect(f"/dc_bills/{bill.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        bill_types = g.sess.query(BillType).order_by(BillType.code)
        bills = g.sess.query(Bill).filter(Bill.batch == batch).order_by(Bill.start_date)
        return make_response(
            render_template(
                "dc_bill_add.html", batch=batch, bill_types=bill_types, bills=bills
            ),
            400,
        )


@e.route("/dc_bill_imports/<int:import_id>")
def dc_bill_import_get(import_id):
    importer = chellow.e.bill_importer.get_bill_import(import_id)
    fields = {}
    if importer is not None:
        imp_fields = importer.make_fields()
        if "successful_bills" in imp_fields and len(imp_fields["successful_bills"]) > 0:
            fields["successful_max_registers"] = max(
                len(bill["reads"]) for bill in imp_fields["successful_bills"]
            )
        fields.update(imp_fields)
        fields["status"] = importer.status()
    if importer.batch_id is not None:
        batch = Batch.get_by_id(g.sess, importer.batch_id)
        return render_template(
            "dc_bill_import.html", batch=batch, importer=importer, **fields
        )
    elif importer.contract_id is not None:
        contract = Contract.get_dc_by_id(g.sess, importer.contract_id)
        return render_template(
            "dc_bill_import_contract.html",
            contract=contract,
            importer=importer,
            **fields,
        )


@e.route("/dc_bills/<int:bill_id>")
def dc_bill_get(bill_id):
    bill = Bill.get_by_id(g.sess, bill_id)
    fields = {"bill": bill}
    try:
        breakdown_dict = loads(bill.breakdown)

        raw_lines = []
        for key in ("raw_lines", "raw-lines"):
            try:
                raw_lines += breakdown_dict[key]
                del breakdown_dict[key]
            except KeyError:
                pass

        rows = set()
        columns = set()
        grid = defaultdict(dict)

        for k, v in tuple(breakdown_dict.items()):
            if k.endswith("-gbp"):
                columns.add("gbp")
                row_name = k[:-4]
                rows.add(row_name)
                grid[row_name]["gbp"] = v
                del breakdown_dict[k]

        for k, v in tuple(breakdown_dict.items()):
            for row_name in sorted(list(rows), key=len, reverse=True):
                if k.startswith(row_name + "-"):
                    col_name = k[len(row_name) + 1 :]
                    columns.add(col_name)
                    grid[row_name][col_name] = csv_make_val(v)
                    del breakdown_dict[k]
                    break

        for k, v in breakdown_dict.items():
            pair = k.split("-")
            row_name = "-".join(pair[:-1])
            column_name = pair[-1]
            rows.add(row_name)
            columns.add(column_name)
            grid[row_name][column_name] = csv_make_val(v)

        column_list = sorted(list(columns))
        for rate_name in [col for col in column_list if col.endswith("rate")]:
            column_list.remove(rate_name)
            column_list.append(rate_name)

        if "gbp" in column_list:
            column_list.remove("gbp")
            column_list.append("gbp")

        row_list = sorted(list(rows))
        fields.update(
            {
                "raw_lines": raw_lines,
                "row_list": row_list,
                "column_list": column_list,
                "grid": grid,
            }
        )
    except SyntaxError:
        pass
    return render_template("dc_bill.html", **fields)


@e.route("/dc_bills/<int:bill_id>/edit")
def dc_bill_edit_get(bill_id):
    bill = Bill.get_by_id(g.sess, bill_id)
    bill_types = g.sess.query(BillType).order_by(BillType.code)
    return render_template("dc_bill_edit.html", bill=bill, bill_types=bill_types)


@e.route("/dc_bills/<int:bill_id>/edit", methods=["DELETE"])
def dc_bill_edit_delete(bill_id):
    try:
        bill = Bill.get_by_id(g.sess, bill_id)
        batch = bill.batch
        bill.delete(g.sess)
        g.sess.commit()
        flash("Bill successfully deleted.")
        return hx_redirect(f"/dc_batches/{batch.id}", 303)
    except BadRequest as e:
        flash(e.description)
        bill_types = g.sess.query(BillType).order_by(BillType.code).all()
        return render_template("dc_bill_edit.html", bill=bill, bill_types=bill_types)


@e.route("/dc_bills/<int:bill_id>/edit", methods=["POST"])
def dc_bill_edit_post(bill_id):
    try:
        bill = Bill.get_by_id(g.sess, bill_id)
        account = req_str("account")
        reference = req_str("reference")
        issue_date = req_date("issue")
        start_date = req_date("start")
        finish_date = req_date("finish")
        kwh = req_decimal("kwh")
        net = req_decimal("net")
        vat = req_decimal("vat")
        gross = req_decimal("gross")
        type_id = req_int("bill_type_id")
        breakdown = req_zish("breakdown")
        bill_type = BillType.get_by_id(g.sess, type_id)

        bill.update(
            account,
            reference,
            issue_date,
            start_date,
            finish_date,
            kwh,
            net,
            vat,
            gross,
            bill_type,
            breakdown,
        )
        g.sess.commit()
        return chellow_redirect(f"/dc_bills/{bill.id}", 303)
    except BadRequest as e:
        flash(e.description)
        bill_types = g.sess.query(BillType).order_by(BillType.code).all()
        return render_template("dc_bill_edit.html", bill=bill, bill_types=bill_types)


@e.route("/dc_contracts")
def dc_contracts_get():
    RateScriptAliasFinish = aliased(RateScript)

    current_dc_contracts = g.sess.scalars(
        select(Contract)
        .join(Party)
        .join(MarketRole)
        .join(
            RateScriptAliasFinish,
            Contract.finish_rate_script_id == RateScriptAliasFinish.id,
        )
        .where(
            MarketRole.code.in_(DC_MARKET_ROLE_CODES),
            RateScriptAliasFinish.finish_date == null(),
        )
        .order_by(MarketRole.code, Contract.name)
    ).all()
    ended_dc_contracts = g.sess.scalars(
        select(Contract)
        .join(Party)
        .join(MarketRole)
        .join(
            RateScriptAliasFinish,
            Contract.finish_rate_script_id == RateScriptAliasFinish.id,
        )
        .where(
            MarketRole.code.in_(DC_MARKET_ROLE_CODES),
            RateScriptAliasFinish.finish_date != null(),
        )
        .order_by(MarketRole.code, Contract.name)
    )
    latest_imports = []
    for contract in current_dc_contracts:
        state = contract.make_state()
        for timestamp, path in state.get("latest_imports", []):
            latest_imports.append((timestamp, contract.name, path))
    latest_imports.sort(reverse=True)

    return render_template(
        "dc_contracts.html",
        current_dc_contracts=current_dc_contracts,
        ended_dc_contracts=ended_dc_contracts,
        latest_imports=latest_imports,
    )


@e.route("/dc_contracts/add", methods=["POST"])
def dc_contracts_add_post():
    try:
        party_id = req_int("party_id")
        name = req_str("name")
        start_date = req_date("start")
        party = Party.get_by_id(g.sess, party_id)
        contract = party.insert_contract(g.sess, name, "{}", {}, start_date, None, {})
        g.sess.commit()
        chellow.e.hh_importer.startup_contract(contract.id)
        return chellow_redirect(f"/dc_contracts/{contract.id}", 303)
    except BadRequest as e:
        flash(e.description)
        initial_date = utc_datetime_now()
        initial_date = Datetime(initial_date.year, initial_date.month, 1)
        parties = g.sess.scalars(
            select(Party)
            .join(MarketRole)
            .join(Participant)
            .filter(MarketRole.code.in_(DC_MARKET_ROLE_CODES))
            .order_by(Participant.code)
        ).all()
        return make_response(
            render_template(
                "dc_contracts_add.html", initial_date=initial_date, parties=parties
            ),
            400,
        )


@e.route("/dc_contracts/add")
def dc_contracts_add_get():
    initial_date = utc_datetime_now()
    initial_date = Datetime(initial_date.year, initial_date.month, 1)
    parties = g.sess.scalars(
        select(Party)
        .join(MarketRole)
        .join(Participant)
        .where(MarketRole.code.in_(DC_MARKET_ROLE_CODES))
        .order_by(Participant.code, MarketRole.code)
    )
    return render_template(
        "dc_contracts_add.html", initial_date=initial_date, parties=parties
    )


@e.route("/dc_contracts/<int:dc_contract_id>")
def dc_contract_get(dc_contract_id):
    rate_scripts = None
    try:
        contract = Contract.get_dc_by_id(g.sess, dc_contract_id)
        rate_scripts = (
            g.sess.query(RateScript)
            .filter(RateScript.contract == contract)
            .order_by(RateScript.start_date.desc())
            .all()
        )
        now = utc_datetime_now()
        last_month_start, last_month_finish = list(
            c_months_u(finish_year=now.year, finish_month=now.month, months=2)
        )[0]
        return render_template(
            "dc_contract.html",
            dc_contract=contract,
            rate_scripts=rate_scripts,
            last_month_start=last_month_start,
            last_month_finish=last_month_finish,
            now=now,
        )
    except BadRequest as e:
        desc = e.description
        flash(desc)
        if desc.startswith("There isn't a contract"):
            raise e
        else:
            return render_template(
                "dc_contract.html",
                contract=contract,
                rate_scripts=rate_scripts,
                last_month_finish=last_month_finish,
            )


@e.route("/dc_contracts/<int:dc_contract_id>/properties")
@requires_editor
def dc_contract_properties_get(dc_contract_id):
    contract = Contract.get_dc_by_id(g.sess, dc_contract_id)
    return render_template("dc_contract_properties.html", dc_contract=contract)


@e.route("/dc_contracts/<int:dc_contract_id>/properties/edit")
@requires_editor
def dc_contract_properties_edit_get(dc_contract_id):
    dc_contract = Contract.get_dc_by_id(g.sess, dc_contract_id)
    return render_template("dc_contract_properties_edit.html", dc_contract=dc_contract)


@e.route("/dc_contracts/<int:dc_contract_id>/properties/edit", methods=["POST"])
def dc_contract_properties_edit_post(dc_contract_id):
    dc_contract = None
    try:
        dc_contract = Contract.get_dc_by_id(g.sess, dc_contract_id)
        properties = req_zish("properties")
        dc_contract.update(
            dc_contract.name, dc_contract.party, dc_contract.charge_script, properties
        )
        g.sess.commit()
        return chellow_redirect(f"/dc_contracts/{dc_contract.id}/properties", 303)
    except BadRequest as e:
        flash(e.description)
        if dc_contract is None:
            raise e
        else:
            return make_response(
                render_template(
                    "dc_contract_properties_edit.html", dc_contract=dc_contract
                ),
                400,
            )


@e.route("/dc_contracts/<int:dc_contract_id>/edit")
def dc_contract_edit_get(dc_contract_id):
    parties = g.sess.scalars(
        select(Party)
        .join(MarketRole)
        .join(Participant)
        .where(MarketRole.code.in_(DC_MARKET_ROLE_CODES))
        .order_by(Participant.code)
    )
    dc_contract = Contract.get_dc_by_id(g.sess, dc_contract_id)
    initial_date = utc_datetime_now()
    return render_template(
        "dc_contract_edit.html",
        parties=parties,
        initial_date=initial_date,
        dc_contract=dc_contract,
    )


@e.route("/dc_contracts/<int:contract_id>/edit", methods=["DELETE"])
def dc_contract_edit_delete(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    contract.delete(g.sess)
    g.sess.commit()
    return hx_redirect("/dc_contracts", 303)


@e.route("/dc_contracts/<int:contract_id>/edit", methods=["POST"])
def dc_contract_edit_post(contract_id):
    contract = None
    try:
        contract = Contract.get_dc_by_id(g.sess, contract_id)
        if "update_state" in request.form:
            state = req_zish("state")
            contract.update_state(state)
            g.sess.commit()
            return chellow_redirect(f"/dc_contracts/{contract.id}", 303)
        elif "ignore_snags" in request.form:
            ignore_date = req_date("ignore")
            g.sess.execute(
                text(
                    "update snag set is_ignored = true from channel, era "
                    "where snag.channel_id = channel.id "
                    "and channel.era_id = era.id "
                    "and era.dc_contract_id = :contract_id "
                    "and snag.finish_date < :ignore_date"
                ),
                params=dict(contract_id=contract.id, ignore_date=ignore_date),
            )
            g.sess.commit()
            return chellow_redirect(f"/dc_contracts/{contract.id}", 303)
        else:
            party_id = req_int("party_id")
            name = req_str("name")
            charge_script = req_str("charge_script")
            party = Party.get_by_id(g.sess, party_id)
            contract.update(name, party, charge_script, contract.make_properties())
            g.sess.commit()
            return chellow_redirect(f"/dc_contracts/{contract.id}", 303)
    except BadRequest as e:
        flash(e.description)
        if contract is None:
            raise e
        else:
            parties = (
                g.sess.query(Party)
                .join(MarketRole)
                .join(Participant)
                .filter(MarketRole.code.in_(DC_MARKET_ROLE_CODES))
                .order_by(Participant.code)
                .all()
            )
            initial_date = utc_datetime_now()
            return make_response(
                render_template(
                    "dc_contract_edit.html",
                    parties=parties,
                    initial_date=initial_date,
                    dc_contract=contract,
                ),
                400,
            )


@e.route("/dc_contracts/<int:contract_id>/hh_imports")
def dc_contract_hh_imports_get(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    processes = chellow.e.hh_importer.get_hh_import_processes(contract.id)
    return render_template(
        "dc_contract_hh_imports.html",
        contract=contract,
        processes=processes,
        parser_names=", ".join(chellow.e.hh_importer.extensions),
    )


@e.route("/dc_contracts/<int:contract_id>/hh_imports", methods=["POST"])
def dc_contract_hh_imports_post(contract_id):
    try:
        contract = Contract.get_dc_by_id(g.sess, contract_id)

        file_item = req_file("import_file")
        f = BytesIO(file_item.stream.read())
        f.seek(0, os.SEEK_END)
        file_size = f.tell()
        f.seek(0)
        hh_import_process = chellow.e.hh_importer.start_hh_import_process(
            contract_id, f, file_item.filename, file_size
        )
        return chellow_redirect(
            f"/dc_contracts/{contract.id}/hh_imports/{hh_import_process.id}",
            303,
        )
    except BadRequest as e:
        if contract is None:
            raise e
        else:
            flash(e.description)
            processes = chellow.e.hh_importer.get_hh_import_processes(contract.id)
            return make_response(
                render_template(
                    "dc_contract_hh_imports.html",
                    contract=contract,
                    processes=processes,
                    parser_names=", ".join(chellow.e.hh_importer.extensions),
                ),
                400,
            )


@e.route("/dc_contracts/<int:contract_id>/test")
def dc_contract_test_get(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    tester = chellow.testing.get_single_tester_contract(contract_id)
    return render_template("dc_contract_test.html", contract=contract, tester=tester)


@e.route("/dc_contracts/<int:contract_id>/test", methods=["POST"])
def dc_contract_test_post(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    chellow.testing.run_single_tester_contract(contract_id)
    return redirect(f"/e/dc_contracts/{contract.id}/test", 303)


@e.route("/dc_contracts/<int:contract_id>/hh_imports/<int:import_id>")
def dc_contract_hh_import_get(contract_id, import_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    process = chellow.e.hh_importer.get_hh_import_processes(contract_id)[import_id]
    return render_template(
        "dc_contract_hh_import.html", contract=contract, process=process
    )


@e.route("/dc_contracts/<int:contract_id>/issues")
def dc_issues_get(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    issues = g.sess.scalars(
        select(Issue)
        .where(Issue.contract == contract)
        .order_by(Issue.is_open.desc(), Issue.date_created)
    )
    bundles = make_issue_bundles(g.sess, issues)

    return render_template("dc_issues.html", contract=contract, issue_bundles=bundles)


@e.route("/dc_contracts/<int:contract_id>/add_issue")
def dc_issue_add_get(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    if "supply_id" in request.values:
        supply_id = req_int("supply_id")
        supply = Supply.get_by_id(g.sess, supply_id)
    else:
        supply = None

    return render_template("dc_issue_add.html", contract=contract, supply=supply)


@e.route("/dc_contracts/<int:contract_id>/add_issue", methods=["POST"])
def dc_issue_add_post(contract_id):
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    try:
        subject = req_str("subject")

        now = utc_datetime_now()
        properties = {"subject": subject, "owner_id": g.user.id}
        if "supply_id" in request.values:
            properties["supply_ids"] = [req_int("supply_id")]
        issue = contract.insert_issue(g.sess, now, properties)
        g.sess.commit()
        return chellow_redirect(f"/dc_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("dc_issue_add.html", contract=contract), 400
        )


@e.route("/dc_issues/<int:issue_id>")
def dc_issue_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    props = issue.properties
    supply_bundles = []
    for supply in g.sess.scalars(
        select(Supply)
        .where(Supply.id.in_(props.get("supply_ids", [])))
        .order_by(Supply.id)
    ).all():
        era = supply.eras[0]
        site = era.get_physical_site(g.sess)
        supply_bundles.append({"supply": supply, "era": supply.eras[0], "site": site})
    if "owner_id" in props:
        owner = User.get_by_id(g.sess, props["owner_id"])
    else:
        owner = None
    return render_template(
        "dc_issue.html", issue=issue, supply_bundles=supply_bundles, owner=owner
    )


@e.route("/dc_issues/<int:issue_id>/edit")
def dc_issue_edit_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    users = g.sess.scalars(
        select(User)
        .join(UserRole)
        .where(UserRole.code == "editor")
        .order_by(User.username)
    )
    return render_template("dc_issue_edit.html", issue=issue, users=users)


@e.route("/dc_issues/<int:issue_id>/edit", methods=["POST"])
def dc_issue_edit_post(issue_id):
    try:
        issue = Issue.get_by_id(g.sess, issue_id)
        date_created = req_date("date_created", resolution="minute")
        is_open = req_checkbox("is_open")
        owner_id = req_int("owner_id")
        subject = req_str("subject")
        props = issue.properties
        props["owner_id"] = owner_id
        props["subject"] = subject

        issue.update(date_created, is_open, props)
        g.sess.commit()
        return chellow_redirect(f"/dc_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        users = g.sess.scalars(
            select(User)
            .join(UserRole)
            .where(UserRole.code == "editor")
            .order_by(User.username)
        )
        return make_response(
            render_template("dc_issue_edit.html", issue=issue, users=users), 400
        )


@e.route("/dc_issues/<int:issue_id>/edit", methods=["DELETE"])
def dc_issue_edit_delete(issue_id):
    try:
        issue = Issue.get_by_id(g.sess, issue_id)
        contract = issue.contract
        issue.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/dc_contracts/{contract.id}/issues", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("dc_issue_edit.html", issue=issue), 400)


@e.route("/dc_issues/<int:issue_id>/attach_supply")
def dc_issue_attach_supply_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    return render_template("dc_issue_attach_supply.html", issue=issue)


@e.route("/dc_issues/<int:issue_id>/attach_supply", methods=["POST"])
def dc_issue_attach_supply_post(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    try:
        mpan_core_str = req_str("mpan_core")
        mpan_core = parse_mpan_core(mpan_core_str)
        supply = Supply.get_by_mpan_core(g.sess, mpan_core)

        props = issue.properties
        supply_ids = props.get("supply_ids", [])
        supply_ids.append(supply.id)
        props["supply_ids"] = supply_ids
        issue.update_properties(props)
        g.sess.commit()
        return chellow_redirect(f"/dc_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("dc_issue_attach_supply.html", issue=issue), 400
        )


@e.route("/dc_issues/<int:issue_id>/add_entry")
def dc_entry_add_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    return render_template("dc_entry_add.html", issue=issue)


@e.route("/dc_issues/<int:issue_id>/add_entry", methods=["POST"])
def dc_entry_add_post(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    try:
        markdown = req_markdown("markdown")

        issue.add_entry(g.sess, markdown)
        g.sess.commit()
        return chellow_redirect(f"/dc_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("dc_entry_add.html", issue=issue), 400)


@e.route("/dc_entries/<int:entry_id>/edit")
def dc_entry_edit_get(entry_id):
    entry = IssueEntry.get_by_id(g.sess, entry_id)
    return render_template("dc_entry_edit.html", entry=entry)


@e.route("/dc_entries/<int:entry_id>/edit", methods=["POST"])
def dc_entry_edit_post(entry_id):
    entry = IssueEntry.get_by_id(g.sess, entry_id)
    try:
        markdown = req_markdown("markdown")
        timestamp = req_date("timestamp")

        entry.update(timestamp, markdown)
        g.sess.commit()
        return chellow_redirect(f"/dc_issues/{entry.issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("dc_entry_edit.html", entry=entry), 400)


@e.route("/dc_entries/<int:entry_id>/edit", methods=["DELETE"])
def dc_entry_edit_delete(entry_id):
    try:
        entry = IssueEntry.get_by_id(g.sess, entry_id)
        issue = entry.issue
        entry.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/dc_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("dc_entry_edit.html", entry=entry), 400)


@e.route("/dc_bills/<int:bill_id>/add_element")
def dc_element_add_get(bill_id):
    bill = Bill.get_by_id(g.sess, bill_id)

    return render_template("dc_element_add.html", bill=bill)


@e.route("/dc_bills/<int:bill_id>/add_element", methods=["POST"])
def dc_element_add_post(bill_id):
    try:
        bill = Bill.get_by_id(g.sess, bill_id)
        name = req_str("name")
        start_date = req_date("start")
        finish_date = req_date("finish")
        net = req_decimal("net")
        breakdown = req_zish("breakdown")

        element = bill.insert_element(
            g.sess, name, start_date, finish_date, net, breakdown
        )
        g.sess.commit()
        return chellow_redirect(f"/dc_elements/{element.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("dc_element_add.html", bill=bill), 400)


@e.route("/dc_elements/<int:element_id>")
def dc_element_get(element_id):
    element = Element.get_by_id(g.sess, element_id)
    return render_template("dc_element.html", element=element)


@e.route("/dc_elements/<int:element_id>/edit")
def dc_element_edit_get(element_id):
    element = Element.get_by_id(g.sess, element_id)
    return render_template("dc_element_edit.html", element=element)


@e.route("/dc_elements/<int:element_id>/edit", methods=["POST"])
def dc_element_edit_post(element_id):
    try:
        element = Element.get_by_id(g.sess, element_id)
        name = req_str("name")
        start_date = req_date("start")
        finish_date = req_date("finish")
        net = req_decimal("net")
        breakdown = req_zish("breakdown")

        element.update(name, start_date, finish_date, net, breakdown)
        g.sess.commit()
        return chellow_redirect(f"/dc_elements/{element.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("dc_element_edit.html", element=element), 400
        )


@e.route("/dc_elements/<int:element_id>/edit", methods=["DELETE"])
def dc_element_edit_delete(element_id):
    try:
        element = Element.get_by_id(g.sess, element_id)
        bill = element.bill
        element.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/dc_bills/{bill.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("dc_element_edit.html", element=element), 400
        )


@e.route("/dc_contracts/<int:contract_id>/add_rate_script")
def dc_rate_script_add_get(contract_id):
    now = utc_datetime_now()
    initial_date = utc_datetime(now.year, now.month)
    contract = Contract.get_dc_by_id(g.sess, contract_id)
    return render_template(
        "dc_rate_script_add.html", now=now, contract=contract, initial_date=initial_date
    )


@e.route("/dc_contracts/<int:contract_id>/add_rate_script", methods=["POST"])
def dc_rate_script_add_post(contract_id):
    try:
        contract = Contract.get_dc_by_id(g.sess, contract_id)
        start_date = req_date("start")
        rate_script = contract.insert_rate_script(g.sess, start_date, {})
        g.sess.commit()
        return chellow_redirect(f"/dc_rate_scripts/{rate_script.id}", 303)
    except BadRequest as e:
        flash(e.description)
        now = utc_datetime_now()
        initial_date = utc_datetime(now.year, now.month)
        return render_template(
            "dc_rate_script_add.html",
            now=now,
            contract=contract,
            initial_date=initial_date,
        )


@e.route("/dc_rate_scripts/<int:dc_rate_script_id>")
def dc_rate_script_get(dc_rate_script_id):
    rate_script = RateScript.get_dc_by_id(g.sess, dc_rate_script_id)
    contract = rate_script.contract
    next_rate_script = (
        g.sess.query(RateScript)
        .filter(
            RateScript.contract == contract,
            RateScript.start_date > rate_script.start_date,
        )
        .order_by(RateScript.start_date)
        .first()
    )
    previous_rate_script = (
        g.sess.query(RateScript)
        .filter(
            RateScript.contract == contract,
            RateScript.start_date < rate_script.start_date,
        )
        .order_by(RateScript.start_date.desc())
        .first()
    )
    rs_example_func = contract_func({}, contract, "rate_script_example")
    rs_example = None if rs_example_func is None else rs_example_func()
    return render_template(
        "dc_rate_script.html",
        dc_rate_script=rate_script,
        previous_rate_script=previous_rate_script,
        next_rate_script=next_rate_script,
        rate_script_example=rs_example,
    )


@e.route("/dc_rate_scripts/<int:dc_rate_script_id>/edit")
def dc_rate_script_edit_get(dc_rate_script_id):
    dc_rate_script = RateScript.get_dc_by_id(g.sess, dc_rate_script_id)
    rs_example_func = contract_func({}, dc_rate_script.contract, "rate_script_example")
    rs_example = None if rs_example_func is None else rs_example_func()

    return render_template(
        "dc_rate_script_edit.html",
        dc_rate_script=dc_rate_script,
        rate_script_example=rs_example,
    )


@e.route("/dc_rate_scripts/<int:dc_rate_script_id>/edit", methods=["DELETE"])
def dc_rate_script_edit_delete(dc_rate_script_id):
    try:
        dc_rate_script = RateScript.get_dc_by_id(g.sess, dc_rate_script_id)
        dc_contract = dc_rate_script.contract
        dc_contract.delete_rate_script(g.sess, dc_rate_script)
        g.sess.commit()
        return hx_redirect(f"/dc_contracts/{dc_contract.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return render_template(
            "dc_rate_script_edit.html", dc_rate_script=dc_rate_script
        )


@e.route("/dc_rate_scripts/<int:dc_rate_script_id>/edit", methods=["POST"])
def dc_rate_script_edit_post(dc_rate_script_id):
    try:
        dc_rate_script = RateScript.get_dc_by_id(g.sess, dc_rate_script_id)
        dc_contract = dc_rate_script.contract
        script = req_zish("script")
        start_date = req_date("start")
        has_finished = req_checkbox("has_finished")
        finish_date = req_date("finish") if has_finished else None
        dc_contract.update_rate_script(
            g.sess, dc_rate_script, start_date, finish_date, script
        )
        g.sess.commit()
        return chellow_redirect(f"/dc_rate_scripts/{dc_rate_script.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return render_template(
            "dc_rate_script_edit.html", dc_rate_script=dc_rate_script
        )


@e.route("/dno_rate_scripts/<int:dno_rate_script_id>")
def dno_rate_script_get(dno_rate_script_id):
    rate_script = RateScript.get_dno_by_id(g.sess, dno_rate_script_id)
    contract = rate_script.contract
    dno = Party.get_dno_by_code(g.sess, contract.name, rate_script.start_date)
    next_rate_script = (
        g.sess.query(RateScript)
        .filter(
            RateScript.contract == contract,
            RateScript.start_date > rate_script.start_date,
        )
        .order_by(RateScript.start_date)
        .first()
    )
    previous_rate_script = (
        g.sess.query(RateScript)
        .filter(
            RateScript.contract == contract,
            RateScript.start_date < rate_script.start_date,
        )
        .order_by(RateScript.start_date.desc())
        .first()
    )
    return render_template(
        "dno_rate_script.html",
        dno=dno,
        rate_script=rate_script,
        previous_rate_script=previous_rate_script,
        next_rate_script=next_rate_script,
    )


@e.route("/dno_rate_scripts/<int:dno_rate_script_id>/edit")
def dno_rate_script_edit_get(dno_rate_script_id):
    dno_rate_script = RateScript.get_dno_by_id(g.sess, dno_rate_script_id)
    dno = Party.get_dno_by_code(
        g.sess, dno_rate_script.contract.name, dno_rate_script.start_date
    )
    return render_template(
        "dno_rate_script_edit.html", rate_script=dno_rate_script, dno=dno
    )


@e.route("/dno_rate_scripts/<int:dno_rate_script_id>/edit", methods=["DELETE"])
def dno_rate_script_edit_delete(dno_rate_script_id):
    try:
        rate_script = RateScript.get_dno_by_id(g.sess, dno_rate_script_id)
        contract = rate_script.contract
        dno = Party.get_dno_by_code(g.sess, contract.name, rate_script.start_date)
        contract.delete_rate_script(g.sess, rate_script)
        g.sess.commit()
        return hx_redirect(f"/dnos/{dno.id}")
    except BadRequest as e:
        flash(e.description)
        return render_template(
            "dno_rate_script_edit.html", rate_script=rate_script, dno=dno
        )


@e.route("/dno_rate_scripts/<int:dno_rate_script_id>/edit", methods=["POST"])
def dno_rate_script_edit_post(dno_rate_script_id):
    try:
        rate_script = RateScript.get_dno_by_id(g.sess, dno_rate_script_id)
        contract = rate_script.contract
        dno = Party.get_dno_by_code(g.sess, contract.name, rate_script.start_date)
        script = req_zish("script")
        start_date = req_date("start")
        has_finished = req_checkbox("has_finished")
        finish_date = req_date("finish") if has_finished else None
        contract.update_rate_script(
            g.sess, rate_script, start_date, finish_date, script
        )
        g.sess.commit()
        return chellow_redirect(f"/dno_rate_scripts/{rate_script.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return render_template(
            "dno_rate_script_edit.html", rate_script=rate_script, dno=dno
        )


@e.route("/dnos/<int:dno_id>/add_rate_script")
def dno_rate_script_add_get(dno_id):
    now = ct_datetime_now()
    initial_date = to_utc(ct_datetime(now.year, now.month))
    dno = Party.get_dno_by_id(g.sess, dno_id)
    return render_template(
        "dno_rate_script_add.html", now=now, dno=dno, initial_date=initial_date
    )


@e.route("/dnos/<int:dno_id>/add_rate_script", methods=["POST"])
def dno_rate_script_add_post(dno_id):
    try:
        dno = Party.get_dno_by_id(g.sess, dno_id)
        contract = Contract.get_dno_by_name(g.sess, dno.dno_code)
        start_date = req_date("start")
        rate_script = contract.insert_rate_script(g.sess, start_date, {})
        g.sess.commit()
        return chellow_redirect(f"/dno_rate_scripts/{rate_script.id}", 303)
    except BadRequest as e:
        flash(e.description)
        now = ct_datetime_now()
        initial_date = to_utc(ct_datetime(now.year, now.month))
        return render_template(
            "dno_rate_script_add.html",
            dno=dno,
            now=now,
            contract=contract,
            initial_date=initial_date,
        )


@e.route("/dnos")
def dnos_get():
    dnos = []
    for dno in (
        g.sess.query(Party)
        .join(MarketRole)
        .filter(MarketRole.code == "R")
        .order_by(Party.dno_code)
    ):
        dno_contract = Contract.get_dno_by_name(g.sess, dno.dno_code)
        dno_dict = {
            "party": dno,
            "contract": dno_contract,
        }
        dnos.append(dno_dict)
    gsp_groups = g.sess.query(GspGroup).order_by(GspGroup.code)
    return render_template("dnos.html", dnos=dnos, gsp_groups=gsp_groups)


@e.route("/dnos/<int:dno_id>")
def dno_get(dno_id):
    dno = Party.get_dno_by_id(g.sess, dno_id)
    dno_contract = Contract.get_dno_by_name(g.sess, dno.dno_code)
    rate_scripts = g.sess.execute(
        select(RateScript)
        .where(RateScript.contract == dno_contract)
        .order_by(RateScript.start_date.desc())
    ).scalars()
    ca_email_address = CA_EMAIL_ADDRESSES.get(dno.dno_code)
    return render_template(
        "dno.html",
        dno=dno,
        dno_contract=dno_contract,
        rate_scripts=rate_scripts,
        ca_email_address=ca_email_address,
    )


@e.route("/dtc_meter_types")
def dtc_meter_types_get():
    dtc_meter_types = g.sess.scalars(select(DtcMeterType).order_by(DtcMeterType.code))
    return render_template("dtc_meter_types.html", dtc_meter_types=dtc_meter_types)


@e.route("/dtc_meter_types/<int:dtc_meter_type_id>")
def dtc_meter_type_get(dtc_meter_type_id):
    dtc_meter_type = DtcMeterType.get_by_id(g.sess, dtc_meter_type_id)
    return render_template("dtc_meter_type.html", dtc_meter_type=dtc_meter_type)


@e.route("/duration_report")
def duration_report_get(ct_now=None):
    ct_now = ct_datetime_now() if ct_now is None else ct_now
    ct_last = ct_now - relativedelta(months=1)
    months = list(c_months_u(start_year=ct_last.year, start_month=ct_last.month))
    month_start, month_finish = months[0]
    return render_template(
        "duration_report.html", month_start=month_start, month_finish=month_finish
    )


@e.route("/elexon")
def elexon_get():
    importer = chellow.e.elexon.importer
    config = Contract.get_non_core_by_name(g.sess, "configuration")
    props = config.make_properties()
    scripting_key = props.get(ELEXON_PORTAL_SCRIPTING_KEY_KEY)
    return render_template(
        "elexon.html", importer=importer, scripting_key=scripting_key
    )


@e.route("/elexon", methods=["POST"])
def elexon_post():
    importer = chellow.e.elexon.importer
    importer.go()
    return chellow_redirect("/elexon", 303)


@e.route("/elexon/edit")
def elexon_edit_get():
    config = Contract.get_non_core_by_name(g.sess, "configuration")
    props = config.make_properties()
    scripting_key = props.get(ELEXON_PORTAL_SCRIPTING_KEY_KEY)
    return render_template("elexon_edit.html", scripting_key=scripting_key)


@e.route("/elexon/edit", methods=["POST"])
def elexon_edit_post():
    scripting_key = req_str("scripting_key")
    config = Contract.get_non_core_by_name(g.sess, "configuration")
    props = config.make_properties()
    props[ELEXON_PORTAL_SCRIPTING_KEY_KEY] = scripting_key
    config.update_properties(props)
    g.sess.commit()
    return chellow_redirect("/elexon", 303)


@e.route("/energisation_statuses")
def energisation_statuses_get():
    energisation_statuses = g.sess.query(EnergisationStatus).order_by(
        EnergisationStatus.code
    )
    return render_template(
        "energisation_statuses.html", energisation_statuses=energisation_statuses
    )


@e.route("/energisation_statuses/<int:energisation_status_id>")
def energisation_status_get(energisation_status_id):
    energisation_status = EnergisationStatus.get_by_id(g.sess, energisation_status_id)
    return render_template(
        "energisation_status.html", energisation_status=energisation_status
    )


@e.route("/eras/<int:era_id>/edit")
def era_edit_get(era_id):
    era = Era.get_by_id(g.sess, era_id)
    energisation_statuses = g.sess.query(EnergisationStatus).order_by(
        EnergisationStatus.code
    )
    pcs = g.sess.query(Pc).order_by(Pc.code)
    cops = g.sess.query(Cop).order_by(Cop.code)
    comms = g.sess.query(Comm).order_by(Comm.code)
    gsp_groups = g.sess.query(GspGroup).order_by(GspGroup.code)
    dtc_meter_types = g.sess.scalars(select(DtcMeterType).order_by(DtcMeterType.code))
    mop_contracts = g.sess.scalars(
        select(Contract)
        .join(Party)
        .join(MarketRole)
        .where(MarketRole.code.in_(MOP_MARKET_ROLE_CODES))
        .order_by(Contract.name)
    )
    dc_contracts = g.sess.scalars(
        select(Contract)
        .join(Party)
        .join(MarketRole)
        .where(MarketRole.code.in_(DC_MARKET_ROLE_CODES))
        .order_by(Contract.name)
    )
    supplier_contracts = (
        g.sess.query(Contract)
        .join(Party)
        .join(MarketRole)
        .filter(MarketRole.code == "X")
        .order_by(Contract.name)
    )
    site_eras = (
        g.sess.query(SiteEra)
        .join(Site)
        .filter(SiteEra.era == era)
        .order_by(Site.code)
        .all()
    )
    return render_template(
        "era_edit.html",
        era=era,
        energisation_statuses=energisation_statuses,
        pcs=pcs,
        cops=cops,
        comms=comms,
        gsp_groups=gsp_groups,
        dtc_meter_types=dtc_meter_types,
        mop_contracts=mop_contracts,
        dc_contracts=dc_contracts,
        supplier_contracts=supplier_contracts,
        site_eras=site_eras,
    )


@e.route("/eras/<int:era_id>/edit/form")
def era_edit_form_get(era_id):
    try:
        era = Era.get_by_id(g.sess, era_id)
        comms = g.sess.scalars(select(Comm).order_by(Comm.code))
        energisation_statuses = g.sess.scalars(
            select(EnergisationStatus).order_by(EnergisationStatus.code)
        )
        default_energisation_status = EnergisationStatus.get_by_code(g.sess, "E")
        dtc_meter_types = g.sess.scalars(
            select(DtcMeterType).order_by(DtcMeterType.code)
        )

        if "start_year" in request.values:
            start_date = req_date("start")
        else:
            start_date = era.start_date

        is_ended = req_checkbox("is_ended")
        if is_ended:
            if "finish_year" in request.values:
                finish_date = req_hh_date("finish")
            elif era.finish_date is None:
                finish_date = start_date
            else:
                finish_date = era.finish_date
        else:
            finish_date = None

        RateScriptAliasStart = aliased(RateScript)
        RateScriptAliasFinish = aliased(RateScript)
        mop_contracts_q = (
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .join(
                RateScriptAliasStart,
                Contract.start_rate_script_id == RateScriptAliasStart.id,
            )
            .join(
                RateScriptAliasFinish,
                Contract.finish_rate_script_id == RateScriptAliasFinish.id,
            )
            .where(
                MarketRole.code.in_(MOP_MARKET_ROLE_CODES),
                start_date >= RateScriptAliasStart.start_date,
            )
            .order_by(Contract.name)
        )
        if finish_date is None:
            mop_contracts_q = mop_contracts_q.where(
                RateScriptAliasFinish.finish_date == null()
            )
        else:
            mop_contracts_q = mop_contracts_q.where(
                or_(
                    RateScriptAliasFinish.finish_date == null(),
                    RateScriptAliasFinish.finish_date >= finish_date,
                )
            )
        mop_contracts = g.sess.scalars(mop_contracts_q)
        dc_contracts_q = (
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .join(
                RateScriptAliasStart,
                Contract.start_rate_script_id == RateScriptAliasStart.id,
            )
            .join(
                RateScriptAliasFinish,
                Contract.finish_rate_script_id == RateScriptAliasFinish.id,
            )
            .where(
                MarketRole.code.in_(DC_MARKET_ROLE_CODES),
                start_date >= RateScriptAliasStart.start_date,
            )
            .order_by(Contract.name)
        )
        if finish_date is None:
            dc_contracts_q = dc_contracts_q.where(
                RateScriptAliasFinish.finish_date == null()
            )
        else:
            dc_contracts_q = dc_contracts_q.where(
                or_(
                    RateScriptAliasFinish.finish_date == null(),
                    RateScriptAliasFinish.finish_date >= finish_date,
                )
            )
        dc_contracts = g.sess.scalars(dc_contracts_q)
        supplier_contracts_q = (
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .join(
                RateScriptAliasStart,
                Contract.start_rate_script_id == RateScriptAliasStart.id,
            )
            .join(
                RateScriptAliasFinish,
                Contract.finish_rate_script_id == RateScriptAliasFinish.id,
            )
            .where(
                MarketRole.code == "X",
                start_date >= RateScriptAliasStart.start_date,
            )
            .order_by(Contract.name)
        )
        if finish_date is None:
            supplier_contracts_q = supplier_contracts_q.where(
                RateScriptAliasFinish.finish_date == null()
            )
        else:
            supplier_contracts_q = supplier_contracts_q.where(
                or_(
                    RateScriptAliasFinish.finish_date == null(),
                    RateScriptAliasFinish.finish_date >= finish_date,
                )
            )
        supplier_contracts = g.sess.scalars(supplier_contracts_q).all()
        dno = era.supply.dno

        participant = dno.participant

        mtc_participants = [
            mtc_participant
            for mtc_participant, mtc in g.sess.execute(
                select(MtcParticipant, Mtc)
                .join(Mtc)
                .where(MtcParticipant.participant == participant)
                .order_by(Mtc.code, MtcParticipant.valid_from.desc())
                .distinct()
            )
        ]
        mtc_participant_id = req_int_none("mtc_participant_id")
        if mtc_participant_id is None:
            mtc_participant = None
        elif mtc_participant_id in {m.id for m in mtc_participants}:
            mtc_participant = MtcParticipant.get_by_id(g.sess, mtc_participant_id)
        else:
            mtc_participant = mtc_participants[0]

        dtc_meter_type_id = req_int_none("dtc_meter_type_id")
        if dtc_meter_type_id is None:
            dtc_meter_type = None
        else:
            dtc_meter_type = DtcMeterType.get_by_id(g.sess, dtc_meter_type_id)

        pcs_q = select(Pc).order_by(Pc.code)
        if mtc_participant is not None and mtc_participant.mtc.code != "800":
            if mtc_participant.is_hh or dtc_meter_type is None:
                pcs_q = pcs_q.where(Pc.code == "00")
            else:
                pcs_q = (
                    pcs_q.join(MtcLlfcSscPc)
                    .join(MtcLlfcSsc)
                    .join(MtcSsc)
                    .where(MtcSsc.mtc_participant == mtc_participant)
                    .distinct()
                )

        pcs = g.sess.scalars(pcs_q).all()
        pc_id = req_int_none("pc_id")
        if pc_id in {p.id for p in pcs}:
            pc = Pc.get_by_id(g.sess, pc_id)
        else:
            pc = pcs[0]

        if dtc_meter_type is not None and dtc_meter_type.code == "H":
            sscs = None
        else:
            if mtc_participant is None or mtc_participant.mtc.code == "800":
                sscs_q = (
                    select(Ssc).distinct().order_by(Ssc.code, Ssc.valid_from.desc())
                )
                if finish_date is None:
                    sscs_q = sscs_q.where(Ssc.valid_to == null())
                else:
                    sscs_q = sscs_q.where(
                        or_(
                            Ssc.valid_to == null(),
                            Ssc.valid_to >= finish_date,
                        )
                    )
            else:
                sscs_q = (
                    select(Ssc)
                    .select_from(MtcSsc)
                    .join(Ssc, MtcSsc.ssc_id == Ssc.id)
                    .join(MtcLlfcSsc, MtcLlfcSsc.mtc_ssc_id == MtcSsc.id)
                    .join(MtcLlfcSscPc)
                    .join(MtcParticipant)
                    .where(
                        MtcParticipant.participant == participant,
                        MtcLlfcSscPc.pc == pc,
                        start_date >= MtcLlfcSscPc.valid_from,
                    )
                    .distinct()
                    .order_by(Ssc.code, Ssc.valid_from.desc())
                )
                if finish_date is None:
                    sscs_q = sscs_q.where(MtcLlfcSscPc.valid_to == null())
                else:
                    sscs_q = sscs_q.where(
                        or_(
                            MtcLlfcSscPc.valid_to == null(),
                            MtcLlfcSscPc.valid_to >= finish_date,
                        )
                    )
            sscs = g.sess.scalars(sscs_q).all()
            ssc_id = req_int_none("ssc_id")
            if ssc_id in {s.id for s in sscs}:
                ssc = Ssc.get_by_id(g.sess, ssc_id)
            elif len(sscs) > 0:
                ssc = sscs[0]
            else:
                ssc = None

        if mtc_participant is None:
            cops = g.sess.scalars(select(Cop).order_by(Cop.code))
        else:
            cops = Cop.get_valid(g.sess, mtc_participant.meter_type)

        if mtc_participant is None:
            imp_llfcs_q = (
                select(Llfc)
                .join(MtcLlfc)
                .where(
                    Llfc.dno == dno,
                    start_date >= Llfc.valid_from,
                    Llfc.is_import == true(),
                )
                .order_by(Llfc.code, Llfc.valid_from.desc())
                .distinct()
            )
            if finish_date is None:
                imp_llfcs_q = imp_llfcs_q.where(Llfc.valid_to == null())
            else:
                imp_llfcs_q = imp_llfcs_q.where(
                    or_(Llfc.valid_to == null(), Llfc.valid_to >= finish_date)
                )
            imp_llfcs = g.sess.scalars(imp_llfcs_q)

            exp_llfcs_q = (
                select(Llfc)
                .join(MtcLlfc)
                .where(
                    Llfc.dno == dno,
                    start_date >= Llfc.valid_from,
                    Llfc.is_import == false(),
                )
                .order_by(Llfc.code, Llfc.valid_from.desc())
                .distinct()
            )
            if finish_date is None:
                exp_llfcs_q = exp_llfcs_q.where(Llfc.valid_to == null())
            else:
                exp_llfcs_q = exp_llfcs_q.where(
                    or_(Llfc.valid_to == null(), Llfc.valid_to >= finish_date)
                )
            exp_llfcs = g.sess.scalars(exp_llfcs_q)
        elif mtc_participant.mtc.code == "800":
            imp_llfcs_q = (
                select(Llfc)
                .where(
                    Llfc.is_import == true(),
                    Llfc.dno == dno,
                    Llfc.valid_from <= start_date,
                )
                .distinct()
                .order_by(Llfc.code, Llfc.valid_from.desc())
            )
            if finish_date is None:
                imp_llfcs_q = imp_llfcs_q.where(Llfc.valid_to == null())
            else:
                imp_llfcs_q = imp_llfcs_q.where(
                    or_(
                        Llfc.valid_to == null(),
                        Llfc.valid_to >= finish_date,
                    )
                )
            imp_llfcs = g.sess.scalars(imp_llfcs_q).all()

            exp_llfcs_q = (
                select(Llfc)
                .where(
                    Llfc.is_import == false(),
                    Llfc.dno == dno,
                    Llfc.valid_from <= start_date,
                )
                .distinct()
                .order_by(Llfc.code, Llfc.valid_from.desc())
            )
            if finish_date is None:
                exp_llfcs_q = exp_llfcs_q.where(Llfc.valid_to == null())
            else:
                exp_llfcs_q = exp_llfcs_q.where(
                    or_(
                        Llfc.valid_to == null(),
                        Llfc.valid_to >= finish_date,
                    )
                )
            exp_llfcs = g.sess.scalars(exp_llfcs_q).all()

        elif pc.code == "00":
            imp_llfcs_q = (
                select(Llfc)
                .join(MtcLlfc)
                .where(
                    MtcLlfc.mtc_participant == mtc_participant,
                    start_date >= Llfc.valid_from,
                    Llfc.is_import == true(),
                )
                .order_by(Llfc.code, Llfc.valid_from.desc())
                .distinct()
            )
            if finish_date is None:
                imp_llfcs_q = imp_llfcs_q.where(Llfc.valid_to == null())
            else:
                imp_llfcs_q = imp_llfcs_q.where(
                    or_(Llfc.valid_to == null(), Llfc.valid_to >= finish_date)
                )
            imp_llfcs = g.sess.scalars(imp_llfcs_q)

            exp_llfcs_q = (
                select(Llfc)
                .join(MtcLlfc)
                .where(
                    MtcLlfc.mtc_participant == mtc_participant,
                    start_date >= Llfc.valid_from,
                    Llfc.valid_to == null(),
                    Llfc.is_import == false(),
                )
                .order_by(Llfc.code, Llfc.valid_from.desc())
                .distinct()
            )
            if finish_date is None:
                exp_llfcs_q = exp_llfcs_q.where(Llfc.valid_to == null())
            else:
                exp_llfcs_q = exp_llfcs_q.where(
                    or_(Llfc.valid_to == null(), Llfc.valid_to >= finish_date)
                )
            exp_llfcs = g.sess.scalars(exp_llfcs_q)

        else:
            mtc_ssc = MtcSsc.find_by_values(g.sess, mtc_participant, ssc, start_date)
            imp_llfcs_q = (
                select(Llfc)
                .join(MtcLlfcSsc)
                .join(MtcLlfcSscPc)
                .where(
                    MtcLlfcSsc.mtc_ssc == mtc_ssc,
                    MtcLlfcSscPc.pc == pc,
                    start_date >= MtcLlfcSscPc.valid_from,
                    Llfc.is_import == true(),
                )
                .distinct()
                .order_by(Llfc.code, Llfc.valid_from.desc())
            )
            if finish_date is None:
                imp_llfcs_q = imp_llfcs_q.where(MtcLlfcSscPc.valid_to == null())
            else:
                imp_llfcs_q = imp_llfcs_q.where(
                    or_(
                        MtcLlfcSscPc.valid_to == null(),
                        MtcLlfcSscPc.valid_to >= finish_date,
                    )
                )
            imp_llfcs = g.sess.scalars(imp_llfcs_q).all()

            exp_llfcs_q = (
                select(Llfc)
                .join(MtcLlfcSsc)
                .join(MtcLlfcSscPc)
                .where(
                    MtcLlfcSsc.mtc_ssc == mtc_ssc,
                    MtcLlfcSscPc.pc == pc,
                    start_date >= MtcLlfcSscPc.valid_from,
                    Llfc.is_import == false(),
                )
                .distinct()
                .order_by(Llfc.code, Llfc.valid_from.desc())
            )
            if finish_date is None:
                exp_llfcs_q = exp_llfcs_q.where(MtcLlfcSscPc.valid_to == null())
            else:
                exp_llfcs_q = exp_llfcs_q.where(
                    or_(
                        MtcLlfcSscPc.valid_to == null(),
                        MtcLlfcSscPc.valid_to >= finish_date,
                    )
                )
            exp_llfcs = g.sess.scalars(exp_llfcs_q).all()

        return render_template(
            "era_edit_form.html",
            era=era,
            finish_date=finish_date,
            energisation_statuses=energisation_statuses,
            default_energisation_status=default_energisation_status,
            mop_contracts=mop_contracts,
            dc_contracts=dc_contracts,
            supplier_contracts=supplier_contracts,
            pcs=pcs,
            pc=pc,
            cops=cops,
            comms=comms,
            sscs=sscs,
            mtc_participants=mtc_participants,
            mtc_participant=mtc_participant,
            start_date=start_date,
            imp_llfcs=imp_llfcs,
            exp_llfcs=exp_llfcs,
            dtc_meter_types=dtc_meter_types,
            dtc_meter_type=dtc_meter_type,
        )
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return render_template(
            "era_edit_form.html",
            mop_contracts=mop_contracts,
            dc_contracts=dc_contracts,
            supplier_contracts=supplier_contracts,
            pcs=pcs,
            pc=pc,
            cops=cops,
            comms=comms,
            sscs=sscs,
            mtc_participants=mtc_participants,
            mtc_participant=mtc_participant,
            dtc_meter_types=dtc_meter_types,
        )


@e.route("/eras/<int:era_id>/edit", methods=["POST"])
def era_edit_post(era_id):
    try:
        era = Era.get_by_id(g.sess, era_id)

        if "attach" in request.form:
            site_code = req_str("site_code")
            site = Site.get_by_code(g.sess, site_code)
            era.attach_site(g.sess, site)
            g.sess.commit()
            return chellow_redirect(f"/supplies/{era.supply.id}", 303)
        elif "detach" in request.form:
            site_id = req_int("site_id")
            site = Site.get_by_id(g.sess, site_id)
            era.detach_site(g.sess, site)
            g.sess.commit()
            return chellow_redirect(f"/supplies/{era.supply.id}", 303)
        elif "locate" in request.form:
            site_id = req_int("site_id")
            site = Site.get_by_id(g.sess, site_id)
            era.set_physical_location(g.sess, site)
            g.sess.commit()
            return chellow_redirect(f"/supplies/{era.supply.id}", 303)
        elif "detach_ca" in request.form:
            is_import = req_bool("is_import")
            if is_import:
                ca_id = era.imp_ca_id
            else:
                ca_id = era.exp_ca_id
            if ca_id is None:
                raise BadRequest(
                    "The there isn't an import: {is_import} CA for this era."
                )
            ca = Ca.get_by_id(g.sess, ca_id)

            eras = g.sess.scalars(
                select(Era)
                .where(or_(Era.imp_ca == ca, Era.exp_ca == ca))
                .order_by(Era.supply_id, Era.start_date.desc())
            ).all()
            if len(eras) < 2:
                raise BadRequest(
                    "This is the last era attached to the CA, so the CA itself "
                    "must be deleted instead."
                )
            if is_import:
                era.imp_ca_id = None
            else:
                era.exp_ca_id = None

            g.sess.commit()
            return chellow_redirect(f"/supplies/{era.supply.id}", 303)
        else:
            start_date = req_date("start")
            is_ended = req_checkbox("is_ended")
            if is_ended:
                finish_date = req_hh_date("finish")
            else:
                finish_date = None
            mop_contract_id = req_int("mop_contract_id")
            mop_contract = Contract.get_mop_by_id(g.sess, mop_contract_id)
            dc_contract_id = req_int("dc_contract_id")
            dc_contract = Contract.get_dc_by_id(g.sess, dc_contract_id)
            msn = req_str("msn")
            pc_id = req_int("pc_id")
            pc = Pc.get_by_id(g.sess, pc_id)
            mtc_participant_id = req_int_none("mtc_participant_id")
            if mtc_participant_id is None:
                mtc_code = None
            else:
                mtc_participant = MtcParticipant.get_by_id(g.sess, mtc_participant_id)
                mtc_code = mtc_participant.mtc.code
            cop_id = req_int("cop_id")
            cop = Cop.get_by_id(g.sess, cop_id)
            comm_id = req_int("comm_id")
            comm = Comm.get_by_id(g.sess, comm_id)
            ssc_id = req_int_none("ssc_id")
            if ssc_id is None:
                ssc = None
                ssc_code = None
            else:
                ssc = Ssc.get_by_id(g.sess, ssc_id)
                ssc_code = ssc.code
            energisation_status_id = req_int("energisation_status_id")
            energisation_status = EnergisationStatus.get_by_id(
                g.sess, energisation_status_id
            )
            dtc_meter_type_id = req_int_none("dtc_meter_type_id")
            if dtc_meter_type_id is None:
                dtc_meter_type = None
            else:
                dtc_meter_type = DtcMeterType.get_by_id(g.sess, dtc_meter_type_id)

            has_imp_mpan = req_checkbox("has_imp_mpan")
            has_exp_mpan = req_checkbox("has_exp_mpan")

            if has_imp_mpan:
                imp_mpan_core_raw = req_str("imp_mpan_core")
                imp_mpan_core = parse_mpan_core(imp_mpan_core_raw)
                imp_llfc_id = req_int("imp_llfc_id")
                imp_llfc = Llfc.get_by_id(g.sess, imp_llfc_id)
                imp_llfc_code = imp_llfc.code
                imp_supplier_contract_id = req_int("imp_supplier_contract_id")
                imp_supplier_contract = Contract.get_supplier_by_id(
                    g.sess, imp_supplier_contract_id
                )
                imp_supplier_account = req_str("imp_supplier_account")
                imp_sc = req_int("imp_sc")
            else:
                imp_mpan_core = None
                imp_sc = None
                imp_supplier_contract = None
                imp_supplier_account = None
                imp_llfc_code = None

            if has_exp_mpan:
                exp_mpan_core_raw = req_str("exp_mpan_core")
                exp_mpan_core = parse_mpan_core(exp_mpan_core_raw)
                exp_llfc_id = req_int("exp_llfc_id")
                exp_llfc = Llfc.get_by_id(g.sess, exp_llfc_id)
                exp_llfc_code = exp_llfc.code
                exp_sc = req_int("exp_sc")
                exp_supplier_contract_id = req_int("exp_supplier_contract_id")
                exp_supplier_contract = Contract.get_supplier_by_id(
                    g.sess, exp_supplier_contract_id
                )
                exp_supplier_account = req_str("exp_supplier_account")
            else:
                exp_mpan_core = None
                exp_llfc_code = None
                exp_sc = None
                exp_supplier_contract = None
                exp_supplier_account = None

            era.supply.update_era(
                g.sess,
                era,
                start_date,
                finish_date,
                mop_contract,
                dc_contract,
                msn,
                pc,
                mtc_code,
                cop,
                comm,
                ssc_code,
                energisation_status,
                dtc_meter_type,
                imp_mpan_core,
                imp_llfc_code,
                imp_supplier_contract,
                imp_supplier_account,
                imp_sc,
                era.imp_ca,
                exp_mpan_core,
                exp_llfc_code,
                exp_supplier_contract,
                exp_supplier_account,
                exp_sc,
                era.exp_ca,
            )
            g.sess.commit()
            return chellow_redirect(f"/supplies/{era.supply.id}", 303)
    except BadRequest as e:
        flash(e.description)
        energisation_statuses = g.sess.query(EnergisationStatus).order_by(
            EnergisationStatus.code
        )
        pcs = g.sess.query(Pc).order_by(Pc.code)
        cops = g.sess.query(Cop).order_by(Cop.code)
        comms = g.sess.execute(select(Comm).order_by(Comm.code)).scalars()
        gsp_groups = g.sess.query(GspGroup).order_by(GspGroup.code)
        mop_contracts = g.sess.scalars(
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .filter(MarketRole.code.in_(MOP_MARKET_ROLE_CODES))
            .order_by(Contract.name)
        )
        dc_contracts = g.sess.scalars(
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .where(MarketRole.code.in_(DC_MARKET_ROLE_CODES))
            .order_by(Contract.name)
        )
        supplier_contracts = g.sess.scalars(
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .where(MarketRole.code == "X")
            .order_by(Contract.name)
        )
        site_eras = (
            g.sess.query(SiteEra)
            .join(Site)
            .filter(SiteEra.era == era)
            .order_by(Site.code)
            .all()
        )
        return make_response(
            render_template(
                "era_edit.html",
                era=era,
                pcs=pcs,
                cops=cops,
                comms=comms,
                gsp_groups=gsp_groups,
                mop_contracts=mop_contracts,
                dc_contracts=dc_contracts,
                supplier_contracts=supplier_contracts,
                site_eras=site_eras,
                energisation_statuses=energisation_statuses,
            ),
            400,
        )


@e.route("/eras/<int:era_id>/edit", methods=["DELETE"])
def era_edit_delete(era_id):
    try:
        era = Era.get_by_id(g.sess, era_id)

        supply = era.supply
        supply.delete_era(g.sess, era)
        g.sess.commit()
        return hx_redirect(f"/supplies/{supply.id}")
    except BadRequest as e:
        flash(e.description)
        return hx_redirect(f"/eras/{era.id}/edit", code=307)


@e.route("/eras/<int:era_id>/add_supplier_bill")
def era_supplier_bill_add_get(era_id):
    era = Era.get_by_id(g.sess, era_id)
    bill_types = g.sess.query(BillType).order_by(BillType.code)
    start_date = account = None
    normal_bill_type_id = (
        g.sess.query(BillType.id).filter(BillType.code == "N").scalar()
    )
    latest_bill = g.sess.scalars(
        select(Bill)
        .join(Batch)
        .join(Contract)
        .join(Party)
        .join(MarketRole)
        .where(Bill.supply == era.supply, MarketRole.code == "X")
        .order_by(Bill.start_date.desc())
    ).first()

    if latest_bill is None:
        next_batch_reference = next_batch_description = ""
    else:
        start_date = latest_bill.finish_date + HH
        account = latest_bill.account
        (
            next_batch_reference,
            next_batch_description,
        ) = latest_bill.batch.contract.get_next_batch_details(g.sess)

    return render_template(
        "era_supplier_bill_add.html",
        era=era,
        bill_types=bill_types,
        start_date=start_date,
        account=account,
        normal_bill_type_id=normal_bill_type_id,
        next_batch_reference=next_batch_reference,
        next_batch_description=next_batch_description,
    )


@e.route("/eras/<int:era_id>/add_supplier_bill", methods=["POST"])
def era_supplier_bill_add_post(era_id):
    try:
        era = Era.get_by_id(g.sess, era_id)

        batch_reference = req_str("batch_reference")
        batch_description = req_str("batch_description")
        date_created = req_date("date_created", resolution="microsecond")

        batch = era.imp_supplier_contract.insert_batch(
            g.sess, batch_reference, batch_description, date_created
        )

        account = req_str("account")
        bill_reference = req_str("bill_reference")
        issue_date = req_date("issue")
        start_date = req_hh_date("start")
        finish_date = req_hh_date("finish")
        kwh = req_decimal("kwh")
        net = req_decimal("net")
        vat = req_decimal("vat")
        gross = req_decimal("gross")
        bill_type_id = req_int("bill_type_id")
        bill_type = BillType.get_by_id(g.sess, bill_type_id)
        breakdown_str = req_str("breakdown")
        breakdown = loads(breakdown_str)
        bill_type = BillType.get_by_id(g.sess, bill_type_id)
        batch.insert_bill(
            g.sess,
            account,
            bill_reference,
            issue_date,
            start_date,
            finish_date,
            kwh,
            net,
            vat,
            gross,
            bill_type,
            breakdown,
            era.supply,
        )
        g.sess.commit()
        return chellow_redirect(f"/supplies/{era.supply.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        bill_types = g.sess.query(BillType).order_by(BillType.code)
        return make_response(
            render_template(
                "era_supplier_bill_add.html",
                era=era,
                bill_types=bill_types,
                start_date=None,
                account=None,
            ),
            400,
        )


@e.route("/glossary")
def glossary_get():
    return render_template(
        "glossary.html",
        glossary_intro=glossary_intro,
        glossary_terms=glossary_terms,
        glossary_elements=glossary_elements,
    )


@e.route("/generator_types")
def generator_types_get():
    generator_types = g.sess.query(GeneratorType).order_by(GeneratorType.code)
    return render_template("generator_types.html", generator_types=generator_types)


@e.route("/generator_types/<int:generator_type_id>")
def generator_type_get(generator_type_id):
    generator_type = GeneratorType.get_by_id(g.sess, generator_type_id)
    return render_template("generator_type.html", generator_type=generator_type)


@e.route("/gsp_groups")
def gsp_groups_get():
    return render_template(
        "gsp_groups.html", groups=g.sess.query(GspGroup).order_by(GspGroup.code).all()
    )


@e.route("/gsp_groups/<int:group_id>")
def gsp_group_get(group_id):
    group = GspGroup.get_by_id(g.sess, group_id)
    return render_template("gsp_group.html", gsp_group=group)


@e.route("/hh_data/<int:datum_id>/edit")
def hh_datum_edit_get(datum_id):
    hh = HhDatum.get_by_id(g.sess, datum_id)
    return render_template("hh_datum_edit.html", hh=hh)


@e.route("/hh_data/<int:datum_id>/edit", methods=["POST"])
def hh_datum_edit_post(datum_id):
    try:
        hh = HhDatum.get_by_id(g.sess, datum_id)
        channel_id = hh.channel.id
        if "delete" in request.values:
            hh.channel.delete_data(g.sess, hh.start_date, hh.start_date)
            g.sess.commit()
            return chellow_redirect(f"/channels/{channel_id}", 303)
        else:
            value = req_decimal("value")
            status = req_str("status")
            channel = hh.channel
            era = channel.era
            imp_mpan_core = era.imp_mpan_core
            exp_mpan_core = era.exp_mpan_core
            mpan_core = imp_mpan_core if channel.imp_related else exp_mpan_core
            HhDatum.insert(
                g.sess,
                [
                    {
                        "mpan_core": mpan_core,
                        "channel_type": channel.channel_type,
                        "start_date": hh.start_date,
                        "value": value,
                        "status": status,
                    }
                ],
            )
            g.sess.commit()
            return chellow_redirect(f"/channels/{channel_id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("hh_datum_edit.html", hh=hh), 400)


@e.route("/isd")
def isd_get():
    importer = chellow.e.isd.importer

    return render_template("isd.html", importer=importer)


@e.route("/isd", methods=["POST"])
def isd_post():
    importer = chellow.e.isd.importer
    importer.go()
    return chellow_redirect("/isd", 303)


@e.route("/issues")
def issues_get():
    mop_contracts = g.sess.scalars(
        select(Contract)
        .join(Issue)
        .join(Party)
        .join(MarketRole)
        .where(MarketRole.code.in_(MOP_MARKET_ROLE_CODES))
        .distinct()
        .order_by(Contract.name)
    ).all()
    dc_contracts = g.sess.scalars(
        select(Contract)
        .join(Issue)
        .join(Party)
        .join(MarketRole)
        .where(MarketRole.code.in_(DC_MARKET_ROLE_CODES))
        .distinct()
        .order_by(Contract.name)
    ).all()
    supplier_contracts = g.sess.scalars(
        select(Contract)
        .join(Issue)
        .join(Party)
        .join(MarketRole)
        .where(MarketRole.code == "X")
        .distinct()
        .order_by(Contract.name)
    ).all()
    owners = g.sess.scalars(
        select(User)
        .join(Issue, User.id == cast(Issue.properties["owner_id"], Integer))
        .distinct()
        .order_by(User.username)
    ).all()
    return render_template(
        "issues.html",
        mop_contracts=mop_contracts,
        dc_contracts=dc_contracts,
        supplier_contracts=supplier_contracts,
        owners=owners,
    )


@e.route("/lafs")
def lafs_get():
    llfc_id = req_int("llfc_id")
    month_start = req_date("timestamp", resolution="month")
    month_start_ct = to_ct(month_start)
    llfc = Llfc.get_by_id(g.sess, llfc_id)
    dno = llfc.dno

    month_start, month_finish = next(
        c_months_u(
            start_year=month_start_ct.year, start_month=month_start_ct.month, months=1
        )
    )
    lafs = g.sess.execute(
        select(Laf)
        .where(
            Laf.llfc == llfc,
            Laf.timestamp >= month_start,
            Laf.timestamp <= month_finish,
        )
        .order_by(Laf.timestamp)
    ).scalars()

    return render_template(
        "lafs.html", dno=dno, llfc=llfc, lafs=lafs, month_start=month_start
    )


@e.route("/lccc")
def lccc_get():
    importer = chellow.e.lccc.importer

    return render_template("lccc.html", importer=importer)


@e.route("/lccc", methods=["POST"])
def lccc_post():
    importer = chellow.e.lccc.importer
    importer.go()
    return chellow_redirect("/lccc", 303)


@e.route("/llfcs")
def llfcs_get():
    dno_id = req_int("dno_id")
    dno = Party.get_dno_by_id(g.sess, dno_id)
    llfcs = g.sess.query(Llfc).filter(Llfc.dno == dno).order_by(Llfc.code)
    return render_template("llfcs.html", llfcs=llfcs, dno=dno)


def _csv_response(fname, titles, rows):
    with StringIO() as f:
        writer = csv.writer(f)
        writer.writerow(titles)
        for row in rows:
            writer.writerow([csv_make_val(v) for v in row])

        return Response(
            f.getvalue(),
            mimetype="text/csv",
            headers={"Content-disposition": f'attachment; filename="{fname}"'},
        )


@e.route("/llfcs/csv")
def llfcs_csv_get():
    dno_id = req_int("dno_id")
    dno = Party.get_dno_by_id(g.sess, dno_id)
    rows = g.sess.execute(
        select(
            Party.dno_code,
            Llfc.code,
            Llfc.description,
            VoltageLevel.code,
            Llfc.is_substation,
            Llfc.is_import,
            Llfc.valid_from,
            Llfc.valid_to,
        )
        .join(Party)
        .join(VoltageLevel)
        .where(Llfc.dno == dno)
        .order_by(Llfc.code)
    ).all()
    titles = (
        "dno_code",
        "code",
        "description",
        "voltage_level",
        "is_substation",
        "is_import",
        "valid_from",
        "valid_to",
    )
    return _csv_response(f"llfcs_{dno.dno_code}.csv", titles, rows)


@e.route("/llfcs/<int:llfc_id>")
def llfc_get(llfc_id):
    llfc = Llfc.get_by_id(g.sess, llfc_id)

    now = ct_datetime_now()
    return render_template("llfc.html", llfc=llfc, now=now)


@e.route("/llfcs/<int:llfc_id>/edit")
def llfc_edit_get(llfc_id):
    llfc = Llfc.get_by_id(g.sess, llfc_id)
    voltage_levels = g.sess.query(VoltageLevel).order_by(VoltageLevel.code).all()
    return render_template("llfc_edit.html", llfc=llfc, voltage_levels=voltage_levels)


@e.route("/llfcs/<int:llfc_id>/edit", methods=["POST"])
def llfc_edit_post(llfc_id):
    try:
        llfc = Llfc.get_by_id(g.sess, llfc_id)
        voltage_level_id = req_int("voltage_level_id")
        voltage_level = VoltageLevel.get_by_id(g.sess, voltage_level_id)
        is_substation = req_checkbox("is_substation")
        llfc.update(
            llfc.description,
            voltage_level,
            is_substation,
            llfc.is_import,
            llfc.valid_from,
            llfc.valid_to,
        )
        g.sess.commit()
        return chellow_redirect(f"/llfcs/{llfc.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return make_response(render_template("llfc_edit.html", llfc=llfc), 400)


@e.route("/market_roles/<int:market_role_id>")
def market_role_get(market_role_id):
    market_role = MarketRole.get_by_id(g.sess, market_role_id)
    return render_template("market_role.html", market_role=market_role)


@e.route("/market_segments")
def market_segments_get():
    market_segments = g.sess.scalars(
        select(MarketSegment).order_by(MarketSegment.code)
    ).all()
    return render_template("market_segments.html", market_segments=market_segments)


@e.route("/market_segments/<int:market_segment_id>")
def market_segment_get(market_segment_id):
    seg = MarketSegment.get_by_id(g.sess, market_segment_id)
    return render_template("market_segment.html", market_segment=seg)


@e.route("/market_roles")
def market_roles_get():
    market_roles = g.sess.query(MarketRole).order_by(MarketRole.code).all()
    return render_template("market_roles.html", market_roles=market_roles)


@e.route("/meter_payment_types")
def meter_payment_types_get():
    meter_payment_types = (
        g.sess.query(MeterPaymentType).order_by(MeterPaymentType.code).all()
    )
    return render_template(
        "meter_payment_types.html", meter_payment_types=meter_payment_types
    )


@e.route("/meter_payment_types/<int:type_id>")
def meter_payment_type_get(type_id):
    meter_payment_type = MeterPaymentType.get_by_id(g.sess, type_id)
    return render_template(
        "meter_payment_type.html", meter_payment_type=meter_payment_type
    )


@e.route("/meter_types")
def meter_types_get():
    meter_types = g.sess.query(MeterType).order_by(MeterType.code)
    return render_template("meter_types.html", meter_types=meter_types)


@e.route("/meter_types/<int:meter_type_id>")
def meter_type_get(meter_type_id):
    meter_type = MeterType.get_by_id(g.sess, meter_type_id)
    return render_template("meter_type.html", meter_type=meter_type)


@e.route("/mop_contracts/<int:contract_id>/batches")
def mop_batches_get(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    batches = g.sess.execute(
        select(
            Batch,
            func.count(Bill.id),
            func.coalesce(func.sum(Bill.net), 0),
            func.coalesce(func.sum(Bill.vat), 0),
            func.coalesce(func.sum(Bill.gross), 0),
        )
        .join(Bill, isouter=True)
        .where(Batch.contract == contract)
        .group_by(Batch.id)
        .order_by(Batch.reference.desc())
    )
    return render_template("mop_batches.html", contract=contract, batches=batches)


@e.route("/mop_contracts/<int:contract_id>/batches/edit")
def mop_batches_edit_get(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    return render_template("mop_batches_edit.html", contract=contract)


@e.route("/mop_contracts/<int:contract_id>/batches/edit", methods=["POST"])
def mop_batches_edit_post(contract_id):
    try:
        contract = Contract.get_mop_by_id(g.sess, contract_id)
        for batch in g.sess.scalars(select(Batch).where(Batch.contract == contract)):
            if len(batch.files) > 0:
                g.sess.execute(delete(Bill).where(Bill.batch == batch))
                g.sess.commit()
        import_id = chellow.e.bill_importer.start_bill_import_contract(contract)
        return hx_redirect(f"/mop_bill_imports/{import_id}")
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("mop_batches_edit.html", contract=contract),
            400,
        )


@e.route("/mop_contracts/<int:contract_id>/batches/add")
def mop_batch_add_get(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    batches = g.sess.scalars(
        select(Batch).where(Batch.contract == contract).order_by(Batch.reference.desc())
    )
    next_batch_reference, next_batch_description = contract.get_next_batch_details(
        g.sess
    )
    return render_template(
        "mop_batch_add.html",
        contract=contract,
        batches=batches,
        next_batch_reference=next_batch_reference,
        next_batch_description=next_batch_description,
    )


@e.route("/mop_contracts/<int:contract_id>/batches/add", methods=["POST"])
def mop_batch_add_post(contract_id):
    try:
        contract = Contract.get_mop_by_id(g.sess, contract_id)
        reference = req_str("reference")
        description = req_str("description")
        date_created = req_date("date_created", resolution="microsecond")

        batch = contract.insert_batch(g.sess, reference, description, date_created)
        g.sess.commit()
        return chellow_redirect(f"/mop_batches/{batch.id}", 303)
    except BadRequest as e:
        flash(e.description)
        batches = (
            g.sess.query(Batch)
            .filter(Batch.contract == contract)
            .order_by(Batch.reference.desc())
        )
        return make_response(
            render_template("mop_batch_add.html", contract=contract, batches=batches),
            303,
        )


@e.route("/mop_batches/<int:batch_id>/edit")
def mop_batch_edit_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    return render_template("mop_batch_edit.html", batch=batch)


@e.route("/mop_batches/<int:batch_id>/edit", methods=["DELETE"])
def mop_batch_edit_delete(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        contract = batch.contract
        batch.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/mop_contracts/{contract.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return render_template("mop_batch_edit.html", batch=batch)


@e.route("/mop_batches/<int:batch_id>/edit", methods=["POST"])
def mop_batch_edit_post(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        if "delete_bills" in request.values:
            g.sess.query(Bill).filter(Bill.batch_id == batch.id).delete(False)
            g.sess.commit()
            return hx_redirect(f"/mop_batches/{batch.id}", 303)
        elif "import_bills" in request.values:
            import_id = chellow.e.bill_importer.start_bill_import(batch)
            return hx_redirect(f"/mop_bill_imports/{import_id}", 303)
        elif "delete_import_bills" in request.values:
            g.sess.execute(delete(Bill).where(Bill.batch == batch))
            g.sess.commit()
            import_id = chellow.e.bill_importer.start_bill_import(batch)
            return hx_redirect(f"/mop_bill_imports/{import_id}", 303)
        else:
            reference = req_str("reference")
            description = req_str("description")
            date_created = req_date("date_created", resolution="microsecond")
            batch.update(g.sess, reference, description, date_created)
            g.sess.commit()
            return chellow_redirect(f"/mop_batches/{batch.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("mop_batch_edit.html", batch=batch),
            400,
        )


@e.route("/mop_batches/<int:batch_id>")
def mop_batch_get(batch_id):
    batch = Batch.get_mop_by_id(g.sess, batch_id)
    bills = g.sess.scalars(
        select(Bill).where(Bill.batch == batch).order_by(Bill.reference)
    ).all()

    config_contract = Contract.get_non_core_by_name(g.sess, "configuration")
    properties = config_contract.make_properties()
    importer_ids = sorted(
        chellow.e.bill_importer.get_bill_import_ids(batch), reverse=True
    )
    report_runs = g.sess.scalars(
        select(ReportRun)
        .where(
            ReportRun.state == "finished",
            ReportRun.title == f"_batch_{batch.reference}",
        )
        .order_by(ReportRun.date_created.desc())
    )
    batch_reports = []
    for report_id in properties.get("batch_reports", []):
        batch_reports.append(Report.get_by_id(g.sess, report_id))
    return render_template(
        "mop_batch.html",
        batch=batch,
        bills=bills,
        importer_ids=importer_ids,
        batch_reports=batch_reports,
        report_runs=report_runs,
    )


@e.route("/mop_batches/<int:batch_id>/upload_file")
def mop_batch_upload_file_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    parser_names = chellow.e.bill_importer.find_parser_names()

    return render_template(
        "mop_batch_upload_file.html", batch=batch, parser_names=parser_names
    )


@e.route("/mop_batches/<int:batch_id>/upload_file", methods=["POST"])
def mop_batch_upload_file_post(batch_id):
    batch = None
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        file_item = request.files["import_file"]
        parser_name = req_str("parser_name")

        batch_file = batch.insert_file(
            g.sess, file_item.filename, file_item.stream.read(), parser_name
        )
        g.sess.commit()
        return chellow_redirect(
            f"/mop_batches/{batch.id}#batch_file_{batch_file.id}", 303
        )
    except BadRequest as e:
        flash(e.description)
        parser_names = chellow.e.bill_importer.find_parser_names()
        return make_response(
            render_template(
                "mop_batch_upload_file.html", batch=batch, parser_names=parser_names
            ),
            400,
        )


@e.route("/mop_batch_files/<int:file_id>")
def mop_batch_file_get(file_id):
    batch_file = BatchFile.get_by_id(g.sess, file_id)
    importer_ids = sorted(
        chellow.e.bill_importer.get_bill_import_ids(batch_file), reverse=True
    )
    return render_template(
        "mop_batch_file.html", batch_file=batch_file, importer_ids=importer_ids
    )


@e.route("/mop_batch_files/<int:file_id>/download")
def mop_batch_file_download_get(file_id):
    batch_file = BatchFile.get_by_id(g.sess, file_id)

    output = make_response(batch_file.data)
    output.headers["Content-Disposition"] = (
        f'attachment; filename="{batch_file.filename}"'
    )
    output.headers["Content-type"] = "application/octet-stream"
    return output


@e.route("/mop_batch_files/<int:file_id>/edit")
def mop_batch_file_edit_get(file_id):
    batch_file = BatchFile.get_by_id(g.sess, file_id)
    parser_names = chellow.e.bill_importer.find_parser_names()
    return render_template(
        "mop_batch_file_edit.html", batch_file=batch_file, parser_names=parser_names
    )


@e.route("/mop_batch_files/<int:file_id>/edit", methods=["POST"])
def mop_batch_file_edit_post(file_id):
    batch_file = None
    try:
        batch_file = BatchFile.get_by_id(g.sess, file_id)

        if "delete" in request.values:
            batch_id = batch_file.batch.id
            batch_file.delete(g.sess)
            g.sess.commit()
            flash("Deletion successful")
            return chellow_redirect(f"/mop_batches/{batch_id}", 303)

        else:
            parser_name = req_str("parser_name")
            batch_file.update(parser_name)
            g.sess.commit()
            flash("Update successful")
            return chellow_redirect(f"/mop_batch_files/{batch_file.id}", 303)

    except BadRequest as e:
        flash(e.description)
        parser_names = chellow.e.bill_importer.find_parser_names()
        return make_response(
            render_template(
                "mop_batch_file_edit.html",
                batch_file=batch_file,
                parser_names=parser_names,
            ),
            400,
        )


@e.route("/mop_bills/<int:bill_id>")
def mop_bill_get(bill_id):
    bill = Bill.get_by_id(g.sess, bill_id)
    elements = g.sess.scalars(
        select(Element).where(Element.bill == bill).order_by(Element.start_date.desc())
    ).all()
    return render_template("mop_bill.html", bill=bill, elements=elements)


@e.route("/mop_bills/<int:bill_id>/edit")
def mop_bill_edit_get(bill_id):
    bill_types = g.sess.query(BillType).order_by(BillType.code).all()
    bill = Bill.get_by_id(g.sess, bill_id)
    return render_template("mop_bill_edit.html", bill=bill, bill_types=bill_types)


@e.route("/mop_bills/<int:bill_id>/edit", methods=["DELETE"])
def mop_bill_edit_delete(bill_id):
    try:
        bill = Bill.get_by_id(g.sess, bill_id)
        bill.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/mop_batches/{bill.batch.id}", 303)
    except BadRequest as e:
        flash(e.description)
        bill_types = g.sess.query(BillType).order_by(BillType.code).all()
        return render_template("mop_bill_edit.html", bill=bill, bill_types=bill_types)


@e.route("/mop_bills/<int:bill_id>/edit", methods=["POST"])
def mop_bill_edit_post(bill_id):
    try:
        bill = Bill.get_by_id(g.sess, bill_id)
        account = req_str("account")
        reference = req_str("reference")
        issue_date = req_date("issue")
        start_date = req_date("start")
        finish_date = req_date("finish")
        kwh = req_decimal("kwh")
        net = req_decimal("net")
        vat = req_decimal("vat")
        gross = req_decimal("gross")
        type_id = req_int("bill_type_id")
        breakdown = req_zish("breakdown")
        bill_type = BillType.get_by_id(g.sess, type_id)

        bill.update(
            account,
            reference,
            issue_date,
            start_date,
            finish_date,
            kwh,
            net,
            vat,
            gross,
            bill_type,
            breakdown,
        )
        g.sess.commit()
        return chellow_redirect(f"/mop_bills/{bill.id}", 303)
    except BadRequest as e:
        flash(e.description)
        bill_types = g.sess.query(BillType).order_by(BillType.code).all()
        return render_template("mop_bill_edit.html", bill=bill, bill_types=bill_types)


@e.route("/mop_bill_imports/<int:import_id>")
def mop_bill_import_get(import_id):
    importer = chellow.e.bill_importer.get_bill_import(import_id)
    fields = {}
    if importer is not None:
        imp_fields = importer.make_fields()
        if "successful_bills" in imp_fields and len(imp_fields["successful_bills"]) > 0:
            fields["successful_max_registers"] = max(
                len(bill["reads"]) for bill in imp_fields["successful_bills"]
            )
        fields.update(imp_fields)
        fields["status"] = importer.status()
    if importer.batch_id is not None:
        batch = Batch.get_by_id(g.sess, importer.batch_id)
        return render_template(
            "mop_bill_import.html", batch=batch, importer=importer, **fields
        )
    elif importer.contract_id is not None:
        contract = Contract.get_mop_by_id(g.sess, importer.contract_id)
        return render_template(
            "mop_bill_import_contract.html",
            contract=contract,
            importer=importer,
            **fields,
        )


@e.route("/mop_batches/<int:batch_id>/add_bill")
def mop_bill_add_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    bill_types = g.sess.query(BillType).order_by(BillType.code)
    bills = g.sess.query(Bill).filter(Bill.batch == batch).order_by(Bill.start_date)
    return render_template(
        "mop_bill_add.html", batch=batch, bill_types=bill_types, bills=bills
    )


@e.route("/mop_batches/<int:batch_id>/add_bill", methods=["POST"])
def mop_bill_add_post(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        mpan_core = req_str("mpan_core")
        mpan_core = parse_mpan_core(mpan_core)
        account = req_str("account")
        reference = req_str("reference")
        issue_date = req_date("issue")
        start_date = req_hh_date("start")
        finish_date = req_hh_date("finish")
        kwh = req_decimal("kwh")
        net = req_decimal("net")
        vat = req_decimal("vat")
        gross = req_decimal("gross")
        bill_type_id = req_int("bill_type_id")
        bill_type = BillType.get_by_id(g.sess, bill_type_id)
        breakdown_str = req_str("breakdown")

        breakdown = loads(breakdown_str)
        bill_type = BillType.get_by_id(g.sess, bill_type_id)
        bill = batch.insert_bill(
            g.sess,
            account,
            reference,
            issue_date,
            start_date,
            finish_date,
            kwh,
            net,
            vat,
            gross,
            bill_type,
            breakdown,
            Supply.get_by_mpan_core(g.sess, mpan_core),
        )
        g.sess.commit()
        return chellow_redirect(f"/mop_bills/{bill.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        bill_types = g.sess.query(BillType).order_by(BillType.code)
        bills = g.sess.query(Bill).filter(Bill.batch == batch).order_by(Bill.start_date)
        return make_response(
            render_template(
                "mop_bill_add.html", batch=batch, bill_types=bill_types, bills=bills
            ),
            400,
        )


@e.route("/mop_contracts/<int:contract_id>/edit")
def mop_contract_edit_get(contract_id):
    parties = g.sess.scalars(
        select(Party)
        .join(MarketRole)
        .join(Participant)
        .where(MarketRole.code.in_(MOP_MARKET_ROLE_CODES))
        .order_by(Participant.code)
    )
    initial_date = utc_datetime_now()
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    return render_template(
        "mop_contract_edit.html",
        contract=contract,
        parties=parties,
        initial_date=initial_date,
    )


@e.route("/mop_contracts/<int:contract_id>/edit", methods=["DELETE"])
def mop_contract_edit_delete(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    contract.delete(g.sess)
    g.sess.commit()
    return hx_redirect("/mop_contracts", 303)


@e.route("/mop_contracts/<int:contract_id>/edit", methods=["POST"])
def mop_contract_edit_post(contract_id):
    try:
        contract = Contract.get_mop_by_id(g.sess, contract_id)
        if "update_state" in request.form:
            state = req_zish("state")
            contract.update_state(state)
            g.sess.commit()
            return chellow_redirect(f"/mop_contracts/{contract.id}", 303)
        elif "ignore_snags" in request.form:
            ignore_date = req_date("ignore")
            g.sess.execute(
                text(
                    "update snag set is_ignored = true from channel, era "
                    "where snag.channel_id = channel.id "
                    "and channel.era_id = era.id "
                    "and era.dc_contract_id = :contract_id "
                    "and snag.finish_date < :ignore_date"
                ),
                params=dict(contract_id=contract.id, ignore_date=ignore_date),
            )
            g.sess.commit()
            return chellow_redirect(f"/mop_contracts/{contract.id}", 303)
        else:
            party_id = req_int("party_id")
            name = req_str("name")
            charge_script = req_str("charge_script")
            properties = req_zish("properties")
            party = Party.get_by_id(g.sess, party_id)
            contract.update(name, party, charge_script, properties)
            g.sess.commit()
            return chellow_redirect(f"/mop_contracts/{contract.id}", 303)
    except BadRequest as e:
        flash(e.description)
        parties = (
            g.sess.query(Party)
            .join(MarketRole)
            .join(Participant)
            .where(MarketRole.code.in_(MOP_MARKET_ROLE_CODES))
            .order_by(Participant.code)
            .all()
        )
        initial_date = utc_datetime_now()
        contract = Contract.get_mop_by_id(g.sess, contract_id)
        return make_response(
            render_template(
                "mop_contract_edit.html",
                contract=contract,
                parties=parties,
                initial_date=initial_date,
            ),
            400,
        )


@e.route("/mop_contracts/<int:contract_id>/test")
def mop_contract_test_get(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    tester = chellow.testing.get_single_tester_contract(contract_id)
    return render_template("mop_contract_test.html", contract=contract, tester=tester)


@e.route("/mop_contracts/<int:contract_id>/test", methods=["POST"])
def mop_contract_test_post(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    chellow.testing.run_single_tester_contract(contract_id)
    return redirect(f"/e/mop_contracts/{contract.id}/test", 303)


@e.route("/mop_bills/<int:bill_id>/add_element")
def mop_element_add_get(bill_id):
    bill = Bill.get_by_id(g.sess, bill_id)

    return render_template("mop_element_add.html", bill=bill)


@e.route("/mop_bills/<int:bill_id>/add_element", methods=["POST"])
def mop_element_add_post(bill_id):
    try:
        bill = Bill.get_by_id(g.sess, bill_id)
        name = req_str("name")
        start_date = req_date("start")
        finish_date = req_date("finish")
        net = req_decimal("net")
        breakdown = req_zish("breakdown")

        element = bill.insert_element(
            g.sess, name, start_date, finish_date, net, breakdown
        )
        g.sess.commit()
        return chellow_redirect(f"/mop_elements/{element.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("mop_element_add.html", bill=bill), 400)


@e.route("/mop_elements/<int:element_id>")
def mop_element_get(element_id):
    element = Element.get_by_id(g.sess, element_id)
    return render_template("mop_element.html", element=element)


@e.route("/mop_elements/<int:element_id>/edit")
def mop_element_edit_get(element_id):
    element = Element.get_by_id(g.sess, element_id)
    return render_template("mop_element_edit.html", element=element)


@e.route("/mop_elements/<int:element_id>/edit", methods=["POST"])
def mop_element_edit_post(element_id):
    try:
        element = Element.get_by_id(g.sess, element_id)
        name = req_str("name")
        start_date = req_date("start")
        finish_date = req_date("finish")
        net = req_decimal("net")
        breakdown = req_zish("breakdown")

        element.update(name, start_date, finish_date, net, breakdown)
        g.sess.commit()
        return chellow_redirect(f"/mop_elements/{element.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("mop_element_edit.html", element=element), 400
        )


@e.route("/mop_elements/<int:element_id>/edit", methods=["DELETE"])
def mop_element_edit_delete(element_id):
    try:
        element = Element.get_by_id(g.sess, element_id)
        bill = element.bill
        element.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/mop_bills/{bill.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("mop_element_edit.html", element=element), 400
        )


@e.route("/mop_contracts/<int:contract_id>/issues")
def mop_issues_get(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    issues = g.sess.scalars(
        select(Issue)
        .where(Issue.contract == contract)
        .order_by(Issue.is_open.desc(), Issue.date_created)
    )
    bundles = make_issue_bundles(g.sess, issues)

    return render_template("mop_issues.html", contract=contract, issue_bundles=bundles)


@e.route("/mop_contracts/<int:contract_id>/add_issue")
def mop_issue_add_get(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    if "supply_id" in request.values:
        supply_id = req_int("supply_id")
        supply = Supply.get_by_id(g.sess, supply_id)
    else:
        supply = None

    return render_template("mop_issue_add.html", contract=contract, supply=supply)


@e.route("/mop_contracts/<int:contract_id>/add_issue", methods=["POST"])
def mop_issue_add_post(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    try:
        subject = req_str("subject")
        now = utc_datetime_now()
        properties = {"subject": subject, "owner_id": g.user.id}
        if "supply_id" in request.values:
            properties["supply_ids"] = [req_int("supply_id")]

        issue = contract.insert_issue(g.sess, now, properties)
        g.sess.commit()
        return chellow_redirect(f"/mop_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("mop_issue_add.html", contract=contract), 400
        )


@e.route("/mop_issues/<int:issue_id>")
def mop_issue_get(issue_id):
    issue = Issue.get_mop_by_id(g.sess, issue_id)
    issue_bundle = make_issue_bundle(g.sess, issue)
    return render_template("mop_issue.html", issue=issue, issue_bundle=issue_bundle)


@e.route("/mop_issues/<int:issue_id>/edit")
def mop_issue_edit_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    users = g.sess.scalars(
        select(User)
        .join(UserRole)
        .where(UserRole.code == "editor")
        .order_by(User.username)
    )
    return render_template("mop_issue_edit.html", issue=issue, users=users)


@e.route("/mop_issues/<int:issue_id>/edit", methods=["POST"])
def mop_issue_edit_post(issue_id):
    try:
        issue = Issue.get_by_id(g.sess, issue_id)
        date_created = req_date("date_created", resolution="minute")
        is_open = req_checkbox("is_open")
        owner_id = req_int("owner_id")
        subject = req_str("subject")
        props = issue.properties
        props["owner_id"] = owner_id
        props["subject"] = subject
        issue.update(date_created, is_open, props)
        g.sess.commit()
        return chellow_redirect(f"/mop_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        users = g.sess.scalars(
            select(User)
            .join(UserRole)
            .where(UserRole.code == "editor")
            .order_by(User.username)
        )
        return make_response(
            render_template("mop_issue_edit.html", issue=issue, users=users), 400
        )


@e.route("/mop_issues/<int:issue_id>/edit", methods=["DELETE"])
def mop_issue_edit_delete(issue_id):
    try:
        issue = Issue.get_by_id(g.sess, issue_id)
        contract = issue.contract
        issue.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/mop_contracts/{contract.id}/issues", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("mop_issue_edit.html", issue=issue), 400)


@e.route("/mop_issues/<int:issue_id>/attach_supply")
def mop_issue_attach_supply_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    return render_template("mop_issue_attach_supply.html", issue=issue)


@e.route("/mop_issues/<int:issue_id>/attach_supply", methods=["POST"])
def mop_issue_attach_supply_post(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    try:
        mpan_core_str = req_str("mpan_core")
        mpan_core = parse_mpan_core(mpan_core_str)
        supply = Supply.get_by_mpan_core(g.sess, mpan_core)

        props = issue.properties
        supply_ids = props.get("supply_ids", [])
        supply_ids.append(supply.id)
        props["supply_ids"] = supply_ids
        issue.update_properties(props)
        g.sess.commit()
        return chellow_redirect(f"/mop_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("mop_issue_attach_supply.html", issue=issue), 400
        )


@e.route("/mop_issues/<int:issue_id>/add_entry")
def mop_entry_add_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    return render_template("mop_entry_add.html", issue=issue)


@e.route("/mop_issues/<int:issue_id>/add_entry", methods=["POST"])
def mop_entry_add_post(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    try:
        markdown = req_markdown("markdown")

        issue.add_entry(g.sess, markdown)
        g.sess.commit()
        return chellow_redirect(f"/mop_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("mop_entry_add.html", issue=issue), 400)


@e.route("/mop_entries/<int:entry_id>/edit")
def mop_entry_edit_get(entry_id):
    entry = IssueEntry.get_by_id(g.sess, entry_id)
    return render_template("mop_entry_edit.html", entry=entry)


@e.route("/mop_entries/<int:entry_id>/edit", methods=["POST"])
def mop_entry_edit_post(entry_id):
    entry = IssueEntry.get_by_id(g.sess, entry_id)
    try:
        markdown = req_markdown("markdown")
        timestamp = req_date("timestamp")

        entry.update(timestamp, markdown)
        g.sess.commit()
        return chellow_redirect(f"/mop_issues/{entry.issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("mop_entry_edit.html", entry=entry), 400)


@e.route("/mop_entries/<int:entry_id>/edit", methods=["DELETE"])
def mop_entry_edit_delete(entry_id):
    try:
        entry = IssueEntry.get_by_id(g.sess, entry_id)
        issue = entry.issue
        entry.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/mop_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("mop_entry_edit.html", entry=entry), 400)


@e.route("/mop_rate_scripts/<int:rate_script_id>")
def mop_rate_script_get(rate_script_id):
    rate_script = RateScript.get_mop_by_id(g.sess, rate_script_id)
    contract = rate_script.contract
    next_rate_script = (
        g.sess.query(RateScript)
        .filter(
            RateScript.contract == contract,
            RateScript.start_date > rate_script.start_date,
        )
        .order_by(RateScript.start_date)
        .first()
    )
    previous_rate_script = (
        g.sess.query(RateScript)
        .filter(
            RateScript.contract == contract,
            RateScript.start_date < rate_script.start_date,
        )
        .order_by(RateScript.start_date.desc())
        .first()
    )
    rs_example_func = contract_func({}, contract, "rate_script_example")
    rs_example = None if rs_example_func is None else rs_example_func()
    return render_template(
        "mop_rate_script.html",
        rate_script=rate_script,
        previous_rate_script=previous_rate_script,
        next_rate_script=next_rate_script,
        rate_script_example=rs_example,
    )


@e.route("/mop_rate_scripts/<int:rate_script_id>/edit")
def mop_rate_script_edit_get(rate_script_id):
    rate_script = RateScript.get_mop_by_id(g.sess, rate_script_id)
    rs_example_func = contract_func({}, rate_script.contract, "rate_script_example")
    rs_example = None if rs_example_func is None else rs_example_func()
    return render_template(
        "mop_rate_script_edit.html",
        rate_script=rate_script,
        rate_script_example=rs_example,
    )


@e.route("/mop_rate_scripts/<int:rate_script_id>/edit", methods=["POST"])
def mop_rate_script_edit_post(rate_script_id):
    rate_script = RateScript.get_mop_by_id(g.sess, rate_script_id)
    contract = rate_script.contract
    if "delete" in request.form:
        contract.delete_rate_script(g.sess, rate_script)
        g.sess.commit()
        return chellow_redirect(f"/mop_contracts/{contract.id}", 303)
    else:
        try:
            script = req_zish("script")
            start_date = req_date("start")
            if "has_finished" in request.form:
                finish_date = req_date("finish")
            else:
                finish_date = None
            contract.update_rate_script(
                g.sess, rate_script, start_date, finish_date, script
            )
            g.sess.commit()
            return chellow_redirect(f"/mop_rate_scripts/{rate_script.id}", 303)
        except BadRequest as e:
            flash(e.description)
            return make_response(
                render_template("mop_rate_script_edit.html", rate_script=rate_script),
                400,
            )


@e.route("/mop_contracts")
def mop_contracts_get():
    RateScriptAliasFinish = aliased(RateScript)

    current_mop_contracts = g.sess.scalars(
        select(Contract)
        .join(Party)
        .join(MarketRole)
        .join(
            RateScriptAliasFinish,
            Contract.finish_rate_script_id == RateScriptAliasFinish.id,
        )
        .where(
            MarketRole.code.in_(MOP_MARKET_ROLE_CODES),
            RateScriptAliasFinish.finish_date == null(),
        )
        .order_by(MarketRole.code, Contract.name)
    ).all()
    ended_mop_contracts = g.sess.scalars(
        select(Contract)
        .join(Party)
        .join(MarketRole)
        .join(
            RateScriptAliasFinish,
            Contract.finish_rate_script_id == RateScriptAliasFinish.id,
        )
        .where(
            MarketRole.code.in_(MOP_MARKET_ROLE_CODES),
            RateScriptAliasFinish.finish_date != null(),
        )
        .order_by(MarketRole.code, Contract.name)
    )
    return render_template(
        "mop_contracts.html",
        current_mop_contracts=current_mop_contracts,
        ended_mop_contracts=ended_mop_contracts,
    )


@e.route("/mop_contracts/add", methods=["POST"])
def mop_contract_add_post():
    try:
        party_id = req_int("party_id")
        name = req_str("name")
        start_date = req_date("start")
        party = Party.get_mop_by_id(g.sess, party_id)
        contract = party.insert_contract(g.sess, name, "", {}, start_date, None, {})
        g.sess.commit()
        return chellow_redirect(f"/mop_contracts/{contract.id}", 303)
    except BadRequest as e:
        flash(e.description)
        initial_date = utc_datetime_now()
        initial_date = Datetime(initial_date.year, initial_date.month, 1)
        parties = g.sess.scalars(
            select(Party)
            .join(MarketRole)
            .join(Participant)
            .where(MarketRole.code.in_(MOP_MARKET_ROLE_CODES))
            .order_by(Participant.code)
        )
        return make_response(
            render_template(
                "mop_contract_add.html", inital_date=initial_date, parties=parties
            ),
            400,
        )


@e.route("/mop_contracts/add")
def mop_contract_add_get():
    initial_date = utc_datetime_now()
    initial_date = Datetime(initial_date.year, initial_date.month, 1)
    parties = g.sess.scalars(
        select(Party)
        .join(MarketRole)
        .join(Participant)
        .where(MarketRole.code.in_(MOP_MARKET_ROLE_CODES))
        .order_by(Participant.code)
    )
    return render_template(
        "mop_contract_add.html", inital_date=initial_date, parties=parties
    )


@e.route("/mop_contracts/<int:contract_id>")
def mop_contract_get(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    rate_scripts = (
        g.sess.query(RateScript)
        .filter(RateScript.contract == contract)
        .order_by(RateScript.start_date.desc())
        .all()
    )
    now = utc_datetime_now()
    last_month_start, last_month_finish = list(
        c_months_u(finish_year=now.year, finish_month=now.month, months=2)
    )[0]
    party = contract.party
    return render_template(
        "mop_contract.html",
        contract=contract,
        rate_scripts=rate_scripts,
        last_month_start=last_month_start,
        last_month_finish=last_month_finish,
        party=party,
        now=now,
    )


@e.route("/mop_contracts/<int:contract_id>/add_rate_script")
def mop_rate_script_add_get(contract_id):
    contract = Contract.get_mop_by_id(g.sess, contract_id)
    now = utc_datetime_now()
    initial_date = utc_datetime(now.year, now.month)
    return render_template(
        "mop_rate_script_add.html", contract=contract, initial_date=initial_date
    )


@e.route("/mop_contracts/<int:contract_id>/add_rate_script", methods=["POST"])
def mop_rate_script_add_post(contract_id):
    try:
        contract = Contract.get_mop_by_id(g.sess, contract_id)
        start_date = req_date("start")
        rate_script = contract.insert_rate_script(g.sess, start_date, {})
        g.sess.commit()
        return chellow_redirect(f"/mop_rate_scripts/{rate_script.id}", 303)
    except BadRequest as e:
        flash(e.description)
        now = utc_datetime_now()
        initial_date = utc_datetime(now.year, now.month)
        return make_response(
            render_template(
                "mop_rate_script_add.html", contract=contract, initial_date=initial_date
            ),
            400,
        )


@e.route("/mtcs")
def mtcs_get():
    mtcs = g.sess.execute(select(Mtc).order_by(Mtc.code)).scalars()
    return render_template("mtcs.html", mtcs=mtcs)


@e.route("/mtcs/<int:mtc_id>")
def mtc_get(mtc_id):
    mtc = g.sess.execute(select(Mtc).where(Mtc.id == mtc_id)).scalar_one()
    return render_template("mtc.html", mtc=mtc)


@e.route("/mtc_participants")
def mtc_participants_get():
    participant_id = req_int("participant_id")
    participant = Participant.get_by_id(g.sess, participant_id)
    mtc_participants = g.sess.execute(
        select(MtcParticipant)
        .join(Mtc)
        .where(MtcParticipant.participant == participant)
        .order_by(Mtc.code)
    ).scalars()
    dno = participant.get_dno(g.sess)
    return render_template(
        "mtc_participants.html", mtc_participants=mtc_participants, dno=dno
    )


@e.route("/mtc_participants/csv")
def mtc_participants_csv_get():
    participant_id = req_int("participant_id")
    participant = Participant.get_by_id(g.sess, participant_id)
    titles = (
        "participant_code",
        "code",
        "is_common",
        "has_related_metering",
        "description",
        "has_comms",
        "is_hh",
        "meter_type",
        "meter_payment_type",
        "tpr_count",
        "valid_from",
        "valid_to",
    )
    rows = g.sess.execute(
        select(
            Participant.code,
            Mtc.code,
            Mtc.is_common,
            Mtc.has_related_metering,
            MtcParticipant.description,
            MtcParticipant.has_comms,
            MtcParticipant.is_hh,
            MeterType.code,
            MeterPaymentType.code,
            MtcParticipant.tpr_count,
            MtcParticipant.valid_from,
            MtcParticipant.valid_to,
        )
        .join(Participant)
        .join(Mtc)
        .join(MeterType)
        .join(MeterPaymentType)
        .where(MtcParticipant.participant == participant)
        .order_by(Mtc.code)
    ).all()
    return _csv_response(f"mtc_participants_{participant.code}.csv", titles, rows)


@e.route("/mtc_participants/<int:mtc_participant_id>")
def mtc_participant_get(mtc_participant_id):
    mtc_participant = MtcParticipant.get_by_id(g.sess, mtc_participant_id)
    dno = mtc_participant.participant.get_dno(g.sess)

    return render_template(
        "mtc_participant.html", mtc_participant=mtc_participant, dno=dno
    )


@e.route("/mtc_sscs")
def mtc_sscs_get():
    participant_id = req_int("participant_id")
    participant = Participant.get_by_id(g.sess, participant_id)
    only_ongoing = req_checkbox("only_ongoing")
    q = (
        select(MtcSsc)
        .join(MtcParticipant)
        .join(Mtc)
        .join(Ssc)
        .where(MtcParticipant.participant == participant)
        .order_by(Mtc.code, Ssc.code)
    )
    if only_ongoing:
        q = q.where(MtcSsc.valid_to == null())
    mtc_sscs = g.sess.execute(q).scalars()
    dno = participant.get_dno(g.sess)
    return render_template("mtc_sscs.html", mtc_sscs=mtc_sscs, dno=dno)


@e.route("/mtc_sscs/csv")
def mtc_sscs_csv_get():
    participant_id = req_int("participant_id")
    participant = Participant.get_by_id(g.sess, participant_id)
    titles = (
        "participant_code",
        "mtc_code",
        "ssc_code",
        "valid_from",
        "valid_to",
    )
    rows = g.sess.execute(
        select(
            Participant.code,
            Mtc.code,
            Ssc.code,
            MtcSsc.valid_from,
            MtcSsc.valid_to,
        )
        .select_from(MtcSsc)
        .join(MtcParticipant)
        .join(MtcParticipant.participant)
        .join(Mtc)
        .join(Ssc)
        .where(MtcParticipant.participant == participant)
        .order_by(Mtc.code, Ssc.code)
    ).all()
    return _csv_response(f"mtc_sscs_{participant.code}.csv", titles, rows)


@e.route("/mtc_sscs/<int:mtc_ssc_id>")
def mtc_ssc_get(mtc_ssc_id):
    mtc_ssc = MtcSsc.get_by_id(g.sess, mtc_ssc_id)
    dno = mtc_ssc.mtc_participant.participant.get_dno(g.sess)

    return render_template("mtc_ssc.html", mtc_ssc=mtc_ssc, dno=dno)


@e.route("/mtc_llfcs")
def mtc_llfcs_get():
    participant_id = req_int("participant_id")
    participant = Participant.get_by_id(g.sess, participant_id)
    only_ongoing = req_checkbox("only_ongoing")
    q = (
        select(MtcLlfc)
        .join(MtcParticipant)
        .join(Mtc)
        .join(Llfc)
        .where(MtcParticipant.participant == participant)
        .order_by(Mtc.code, Llfc.code)
    )
    if only_ongoing:
        q = q.where(MtcLlfc.valid_to == null())
    mtc_llfcs = g.sess.execute(q).scalars()
    dno = participant.get_dno(g.sess)
    return render_template("mtc_llfcs.html", mtc_llfcs=mtc_llfcs, dno=dno)


@e.route("/mtc_llfcs/csv")
def mtc_llfcs_csv_get():
    participant_id = req_int("participant_id")
    participant = Participant.get_by_id(g.sess, participant_id)
    titles = (
        "participant_code",
        "mtc_code",
        "llfc_code",
        "valid_from",
        "valid_to",
    )
    rows = g.sess.execute(
        select(
            Participant.code,
            Mtc.code,
            Llfc.code,
            MtcLlfc.valid_from,
            MtcLlfc.valid_to,
        )
        .select_from(MtcLlfc)
        .join(MtcParticipant)
        .join(Participant)
        .join(Mtc)
        .join(Llfc)
        .where(MtcParticipant.participant == participant)
        .order_by(Mtc.code, Llfc.code)
    ).all()
    return _csv_response(f"mtc_sscs_{participant.code}.csv", titles, rows)


@e.route("/mtc_llfcs/<int:mtc_llfc_id>")
def mtc_llfc_get(mtc_llfc_id):
    mtc_llfc = MtcLlfc.get_by_id(g.sess, mtc_llfc_id)
    dno = mtc_llfc.mtc_participant.participant.get_dno(g.sess)

    return render_template("mtc_llfc.html", mtc_llfc=mtc_llfc, dno=dno)


@e.route("/mtc_llfc_ssc_pcs")
def mtc_llfc_ssc_pcs_get():
    dno_id = req_int("dno_id")
    dno = Party.get_dno_by_id(g.sess, dno_id)
    only_ongoing = req_checkbox("only_ongoing")
    q = (
        select(MtcLlfcSscPc)
        .join(Pc)
        .join(MtcLlfcSsc)
        .join(Llfc)
        .join(MtcSsc)
        .join(Ssc)
        .join(MtcParticipant)
        .join(Mtc)
        .where(Llfc.dno == dno)
        .order_by(
            Pc.code, Llfc.code, Ssc.code, Mtc.code, MtcLlfcSscPc.valid_from.desc()
        )
        .options(
            joinedload(MtcLlfcSscPc.pc),
            joinedload(MtcLlfcSscPc.mtc_llfc_ssc),
            joinedload(MtcLlfcSscPc.mtc_llfc_ssc).joinedload(MtcLlfcSsc.llfc),
            joinedload(MtcLlfcSscPc.mtc_llfc_ssc).joinedload(MtcLlfcSsc.mtc_ssc),
            joinedload(MtcLlfcSscPc.mtc_llfc_ssc)
            .joinedload(MtcLlfcSsc.mtc_ssc)
            .joinedload(MtcSsc.ssc),
            joinedload(MtcLlfcSscPc.mtc_llfc_ssc)
            .joinedload(MtcLlfcSsc.mtc_ssc)
            .joinedload(MtcSsc.mtc_participant),
            joinedload(MtcLlfcSscPc.mtc_llfc_ssc)
            .joinedload(MtcLlfcSsc.mtc_ssc)
            .joinedload(MtcSsc.mtc_participant)
            .joinedload(MtcParticipant.mtc),
        )
    )
    if only_ongoing:
        q = q.where(MtcLlfcSscPc.valid_to == null())
    combos = g.sess.execute(q).scalars()
    return render_template("mtc_llfc_ssc_pcs.html", mtc_llfc_ssc_pcs=combos, dno=dno)


@e.route("/mtc_llfc_ssc_pcs/csv")
def mtc_llfc_ssc_pcs_csv_get():
    dno_id = req_int("dno_id")
    dno = Party.get_dno_by_id(g.sess, dno_id)
    titles = (
        "dno_code",
        "pc_code",
        "llfc_code",
        "ssc_code",
        "mtc_code",
        "valid_from",
        "valid_to",
    )
    rows = g.sess.execute(
        select(
            Party.dno_code,
            Pc.code,
            Llfc.code,
            Ssc.code,
            Mtc.code,
            MtcLlfcSscPc.valid_from,
            MtcLlfcSscPc.valid_to,
        )
        .select_from(MtcLlfcSscPc)
        .join(Pc)
        .join(MtcLlfcSsc)
        .join(Llfc)
        .join(Party)
        .join(MtcSsc)
        .join(Ssc)
        .join(MtcParticipant)
        .join(Mtc)
        .where(Llfc.dno == dno)
        .order_by(
            Pc.code, Llfc.code, Ssc.code, Mtc.code, MtcLlfcSscPc.valid_from.desc()
        )
    ).all()
    return _csv_response(f"mtc_llfc_ssc_pcs_{dno.dno_code}.csv", titles, rows)


@e.route("/mtc_llfc_ssc_pcs/<int:combo_id>")
def mtc_llfc_ssc_pc_get(combo_id):
    combo = MtcLlfcSscPc.get_by_id(g.sess, combo_id)
    return render_template("mtc_llfc_ssc_pc.html", mtc_llfc_ssc_pc=combo)


@e.route("/mtc_llfc_sscs")
def mtc_llfc_sscs_get():
    participant_id = req_int("participant_id")
    participant = Participant.get_by_id(g.sess, participant_id)
    only_ongoing = req_checkbox("only_ongoing")
    q = (
        select(MtcLlfcSsc)
        .join(Llfc)
        .join(MtcSsc)
        .join(Ssc)
        .join(MtcParticipant)
        .join(Mtc)
        .where(MtcParticipant.participant == participant)
        .order_by(Llfc.code, Ssc.code, Mtc.code, MtcLlfcSsc.valid_from.desc())
        .options(
            joinedload(MtcLlfcSsc.llfc),
            joinedload(MtcLlfcSsc.mtc_ssc),
            joinedload(MtcLlfcSsc.mtc_ssc).joinedload(MtcSsc.ssc),
            joinedload(MtcLlfcSsc.mtc_ssc).joinedload(MtcSsc.mtc_participant),
            joinedload(MtcLlfcSsc.mtc_ssc)
            .joinedload(MtcSsc.mtc_participant)
            .joinedload(MtcParticipant.mtc),
        )
    )
    if only_ongoing:
        q = q.where(MtcLlfcSsc.valid_to == null())
    combos = g.sess.execute(q).scalars()
    dno = participant.get_dno(g.sess)
    return render_template("mtc_llfc_sscs.html", mtc_llfc_sscs=combos, dno=dno)


@e.route("/mtc_llfc_sscs/csv")
def mtc_llfc_sscs_csv_get():
    participant_id = req_int("participant_id")
    participant = Participant.get_by_id(g.sess, participant_id)
    titles = (
        "participant_code",
        "llfc_code",
        "ssc_code",
        "mtc_code",
        "valid_from",
        "valid_to",
    )
    rows = g.sess.execute(
        select(
            Participant.code,
            Llfc.code,
            Ssc.code,
            Mtc.code,
            MtcLlfcSsc.valid_from,
            MtcLlfcSsc.valid_to,
        )
        .select_from(MtcLlfcSsc)
        .join(MtcSsc)
        .join(MtcParticipant)
        .join(Participant)
        .join(Mtc)
        .join(Llfc)
        .join(Ssc)
        .where(MtcParticipant.participant == participant)
        .order_by(Llfc.code, Ssc.code, Mtc.code, MtcLlfcSsc.valid_from.desc())
    ).all()
    return _csv_response(f"mtc_llfc_sscs_{participant.code}.csv", titles, rows)


@e.route("/mtc_llfc_sscs/<int:combo_id>")
def mtc_llfc_ssc_get(combo_id):
    combo = MtcLlfcSsc.get_by_id(g.sess, combo_id)
    dno = combo.mtc_ssc.mtc_participant.participant.get_dno(g.sess)
    return render_template("mtc_llfc_ssc.html", mtc_llfc_ssc=combo, dno=dno)


@e.route("/neso")
def neso_get():
    importer = chellow.e.neso.importer
    config = Contract.get_non_core_by_name(g.sess, "configuration")
    now_ct = ct_datetime_now()
    fy_year = now_ct.year if now_ct.month > 3 else now_ct.year - 1
    fy_start = to_utc(ct_datetime(fy_year, 4, 1))
    tnuos_rs = g.sess.scalars(
        select(RateScript)
        .join(RateScript.contract)
        .join(Party)
        .join(MarketRole)
        .where(
            MarketRole.code == "Z",
            RateScript.start_date >= fy_start,
            Contract.name == "tnuos",
        )
        .order_by(RateScript.start_date.desc())
    )

    return render_template(
        "neso.html",
        importer=importer,
        config_state=config.make_state(),
        tnuos_rs=tnuos_rs,
    )


@e.route("/neso", methods=["POST"])
def neso_post():
    importer = chellow.e.neso.importer
    importer.go()
    return chellow_redirect("/neso", 303)


@e.route("/ods_monthly_duration")
def ods_monthly_duration_get():
    now = Datetime.utcnow()
    month_start = Datetime(now.year, now.month, 1) - relativedelta(months=1)
    month_finish = Datetime(now.year, now.month, 1) - HH
    return render_template(
        "ods_monthly_duration.html", month_start=month_start, month_finish=month_finish
    )


@e.route("/participants/<int:participant_id>")
def participant_get(participant_id):
    participant = Participant.get_by_id(g.sess, participant_id)
    return render_template("participant.html", participant=participant)


@e.route("/participants")
def participants_get():
    participants = g.sess.query(Participant).order_by(Participant.code).all()
    return render_template("participants.html", participants=participants)


@e.route("/parties/<int:party_id>")
def party_get(party_id):
    party = Party.get_by_id(g.sess, party_id)
    return render_template(
        "party.html",
        party=party,
        DC_MARKET_ROLE_CODES=DC_MARKET_ROLE_CODES,
        MOP_MARKET_ROLE_CODE=MOP_MARKET_ROLE_CODES,
    )


@e.route("/parties")
def parties_get():
    return render_template(
        "parties.html",
        parties=g.sess.query(Party)
        .join(MarketRole)
        .order_by(Party.name, MarketRole.code)
        .all(),
    )


@e.route("/pcs")
def pcs_get():
    return render_template("pcs.html", pcs=g.sess.query(Pc).order_by(Pc.code))


@e.route("/pcs/<int:pc_id>")
def pc_get(pc_id):
    pc = Pc.get_by_id(g.sess, pc_id)
    return render_template("pc.html", pc=pc)


@e.route("/supplier_bills/<int:bill_id>/add_read")
def read_add_get(bill_id):
    read_types = g.sess.scalars(select(ReadType).order_by(ReadType.code)).all()
    estimated_read_type = ReadType.get_by_code(g.sess, "E")
    tprs = g.sess.scalars(select(Tpr).order_by(Tpr.code))
    bill = Bill.get_by_id(g.sess, bill_id)
    coefficient = 1
    mpan_str = msn = previous_date = previous_value = previous_type_id = None

    era = bill.supply.find_era_at(g.sess, bill.start_date)
    if era is not None:
        mpan_str = era.imp_mpan_core
        msn = era.msn

    prev_read = g.sess.scalars(
        select(RegisterRead)
        .join(Bill)
        .where(
            Bill.supply == bill.supply, RegisterRead.present_date <= bill.finish_date
        )
        .order_by(RegisterRead.present_date.desc())
    ).first()
    if prev_read is not None:
        previous_date = prev_read.present_date
        previous_value = prev_read.present_value
        previous_type_id = prev_read.present_type.id

    return render_template(
        "read_add.html",
        bill=bill,
        read_types=read_types,
        tprs=tprs,
        coefficient=coefficient,
        mpan_str=mpan_str,
        msn=msn,
        previous_date=previous_date,
        previous_value=previous_value,
        previous_type_id=previous_type_id,
        estimated_read_type_id=estimated_read_type.id,
    )


@e.route("/supplier_bills/<int:bill_id>/add_read", methods=["POST"])
def read_add_post(bill_id):
    try:
        bill = Bill.get_by_id(g.sess, bill_id)
        tpr_id = req_int("tpr_id")
        tpr = Tpr.get_by_id(g.sess, tpr_id)
        coefficient = req_decimal("coefficient")
        units_str = req_str("units")
        msn = req_str("msn")
        mpan_str = req_str("mpan")
        previous_date = req_date("previous")
        previous_value = req_decimal("previous_value")
        previous_type_id = req_int("previous_type_id")
        previous_type = ReadType.get_by_id(g.sess, previous_type_id)
        present_date = req_date("present")
        present_value = req_decimal("present_value")
        present_type_id = req_int("present_type_id")
        present_type = ReadType.get_by_id(g.sess, present_type_id)

        bill.insert_read(
            g.sess,
            tpr,
            coefficient,
            units_str,
            msn,
            mpan_str,
            previous_date,
            previous_value,
            previous_type,
            present_date,
            present_value,
            present_type,
        )
        g.sess.commit()
        return chellow_redirect(f"/supplier_bills/{bill.id}", 303)
    except BadRequest as e:
        flash(e.description)
        read_types = g.sess.query(ReadType).order_by(ReadType.code)
        tprs = g.sess.query(Tpr).order_by(Tpr.code)
        return make_response(
            render_template(
                "read_add.html", bill=bill, read_types=read_types, tprs=tprs
            ),
            400,
        )


@e.route("/reads/<int:read_id>/edit")
def read_edit_get(read_id):
    read = RegisterRead.get_by_id(g.sess, read_id)
    read_types = g.sess.query(ReadType).order_by(ReadType.code).all()
    tprs = g.sess.query(Tpr).order_by(Tpr.code).all()
    return render_template(
        "read_edit.html", read=read, read_types=read_types, tprs=tprs
    )


@e.route("/reads/<int:read_id>/edit", methods=["POST"])
def read_edit_post(read_id):
    try:
        read = RegisterRead.get_by_id(g.sess, read_id)
        if "update" in request.values:
            tpr_id = req_int("tpr_id")
            tpr = Tpr.get_by_id(g.sess, tpr_id)
            coefficient = req_decimal("coefficient")
            units = req_str("units")
            msn = req_str("msn")
            mpan_str = req_str("mpan")
            previous_date = req_date("previous")
            previous_value = req_decimal("previous_value")
            previous_type_id = req_int("previous_type_id")
            previous_type = ReadType.get_by_id(g.sess, previous_type_id)
            present_date = req_date("present")
            present_value = req_decimal("present_value")
            present_type_id = req_int("present_type_id")
            present_type = ReadType.get_by_id(g.sess, present_type_id)

            read.update(
                tpr,
                coefficient,
                units,
                msn,
                mpan_str,
                previous_date,
                previous_value,
                previous_type,
                present_date,
                present_value,
                present_type,
            )
            g.sess.commit()
            return chellow_redirect(f"/supplier_bills/{read.bill.id}", 303)
        elif "delete" in request.values:
            bill = read.bill
            read.delete(g.sess)
            g.sess.commit()
            return chellow_redirect(f"/supplier_bills/{bill.id}", 303)
    except BadRequest as e:
        flash(e.description)
        read_types = g.sess.query(ReadType).order_by(ReadType.code).all()
        tprs = g.sess.query(Tpr).order_by(Tpr.code).all()
        return make_response(
            render_template(
                "read_edit.html", read=read, read_types=read_types, tprs=tprs
            ),
            400,
        )


@e.route("/read_types")
def read_types_get():
    read_types = g.sess.query(ReadType).order_by(ReadType.code)
    return render_template("read_types.html", read_types=read_types)


@e.route("/read_types/<int:read_type_id>")
def read_type_get(read_type_id):
    read_type = ReadType.get_by_id(g.sess, read_type_id)
    return render_template("read_type.html", read_type=read_type)


@e.route("/sites/<int:site_id>/energy_management")
def site_energy_management_get(site_id):
    site = Site.get_by_id(g.sess, site_id)

    now = utc_datetime_now()
    now_ct = to_ct(now)
    months = list(
        c_months_u(finish_year=now_ct.year, finish_month=now_ct.month, months=2)
    )
    last_month_start, last_month_finish = months[0]
    last_month_start_ct = to_ct(last_month_start)
    last_month_finish_ct = to_ct(last_month_finish)

    supply_dicts = []
    for era in g.sess.scalars(
        select(Era)
        .join(SiteEra)
        .join(Supply)
        .join(Party)
        .where(
            SiteEra.site == site,
            Era.finish_date == null(),
            Party.dno_code != "88",
        )
    ):
        first_era = g.sess.scalars(
            select(Era).where(Era.supply == era.supply).order_by(Era.start_date)
        ).first()
        supply_dicts.append({"last_era": era, "first_era": first_era})

    return render_template(
        "em_site.html",
        site=site,
        supply_dicts=supply_dicts,
        now=now,
        last_month_start=last_month_start,
        last_month_finish=last_month_finish,
        last_month_start_ct=last_month_start_ct,
        last_month_finish_ct=last_month_finish_ct,
    )


@e.route("/site_snags")
def site_snags_get():
    snags = (
        g.sess.query(Snag)
        .filter(Snag.is_ignored == false(), Snag.site_id != null())
        .order_by(Snag.start_date.desc(), Snag.id)
        .all()
    )
    site_count = (
        g.sess.query(Snag)
        .join(Site)
        .filter(Snag.is_ignored == false())
        .distinct(Site.id)
        .count()
    )
    return render_template("site_snags.html", snags=snags, site_count=site_count)


@e.route("/site_snags/<int:snag_id>/edit")
def site_snag_edit_get(snag_id):
    snag = Snag.get_by_id(g.sess, snag_id)
    return render_template("site_snag_edit.html", snag=snag)


@e.route("/site_snags/<int:snag_id>/edit", methods=["POST"])
def site_snag_edit_post(snag_id):
    try:
        ignore = req_checkbox("ignore")
        snag = Snag.get_by_id(g.sess, snag_id)
        snag.set_is_ignored(ignore)
        g.sess.commit()
        return chellow_redirect(f"/site_snags/{snag.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return make_response(render_template("site_snag_edit.html", snag=snag), 400)


@e.route("/sites/<int:site_id>/site_snags")
def site_site_snags_get(site_id):
    site = Site.get_by_id(g.sess, site_id)
    snags = g.sess.scalars(
        select(Snag)
        .where(Snag.is_ignored == false(), Snag.site == site)
        .order_by(Snag.start_date.desc(), Snag.id)
    )
    return render_template("site_site_snags.html", site=site, snags=snags)


@e.route("/site_snags/edit")
def site_snags_edit_get():
    return render_template("site_snags_edit.html")


@e.route("/site_snags/edit", methods=["POST"])
def site_snags_edit_post():
    try:
        finish_date = req_date("ignore")
        g.sess.execute(
            "update snag set is_ignored = true "
            "where snag.site_id is not null and "
            "snag.finish_date < :finish_date",
            {"finish_date": finish_date},
        )
        g.sess.commit()
        return chellow_redirect("/site_snags", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(render_template("site_snags_edit.html"), 400)


@e.route("/site_snags/<int:snag_id>")
def site_snag_get(snag_id):
    snag = Snag.get_by_id(g.sess, snag_id)
    return render_template("site_snag.html", snag=snag)


@e.route("/sites/<int:site_id>/energy_management/hh_data")
def em_hh_data_get(site_id):
    caches = {}
    site = Site.get_by_id(g.sess, site_id)

    timestamp = req_date("timestamp", resolution="month")
    ts_ct = to_ct(timestamp)
    start_date, finish_date = next(
        c_months_u(start_year=ts_ct.year, start_month=ts_ct.month, months=1)
    )

    supplies = (
        g.sess.execute(
            select(Supply)
            .join(Era)
            .join(SiteEra)
            .join(Source)
            .join(Party)
            .where(
                SiteEra.site == site,
                SiteEra.is_physical == true(),
                Era.start_date <= finish_date,
                or_(Era.finish_date == null(), Era.finish_date >= start_date),
                Source.code != "sub",
                Party.dno_code != "88",
            )
            .order_by(Supply.id)
            .distinct()
            .options(joinedload(Supply.source), joinedload(Supply.generator_type))
        )
        .scalars()
        .all()
    )

    data = iter(
        g.sess.query(HhDatum)
        .join(Channel)
        .join(Era)
        .filter(
            Channel.channel_type == "ACTIVE",
            Era.supply_id.in_([s.id for s in supplies]),
            HhDatum.start_date >= start_date,
            HhDatum.start_date <= finish_date,
        )
        .order_by(HhDatum.start_date, Era.supply_id)
        .options(
            joinedload(HhDatum.channel)
            .joinedload(Channel.era)
            .joinedload(Era.supply)
            .joinedload(Supply.source)
        )
    )
    datum = next(data, None)

    hh_data = []
    for hh_date in hh_range(caches, start_date, finish_date):
        sups = []
        hh_dict = {
            "start_date": hh_date,
            "supplies": sups,
            "export_kwh": 0,
            "import_kwh": 0,
            "parasitic_kwh": 0,
            "generated_kwh": 0,
            "third_party_import_kwh": 0,
            "third_party_export_kwh": 0,
        }
        hh_data.append(hh_dict)
        for supply in supplies:
            sup_hh = {}
            sups.append(sup_hh)
            while (
                datum is not None
                and datum.start_date == hh_date
                and datum.channel.era.supply_id == supply.id
            ):
                channel = datum.channel
                imp_related = channel.imp_related
                hh_float_value = float(datum.value)
                source_code = channel.era.supply.source.code

                prefix = "import_" if imp_related else "export_"
                sup_hh[prefix + "kwh"] = datum.value
                sup_hh[prefix + "status"] = datum.status

                if not imp_related and source_code in ("grid", "gen-grid"):
                    hh_dict["export_kwh"] += hh_float_value
                if imp_related and source_code in ("grid", "gen-grid"):
                    hh_dict["import_kwh"] += hh_float_value
                if (imp_related and source_code == "gen") or (
                    not imp_related and source_code == "gen-grid"
                ):
                    hh_dict["generated_kwh"] += hh_float_value
                if (not imp_related and source_code == "gen") or (
                    imp_related and source_code == "gen-grid"
                ):
                    hh_dict["parasitic_kwh"] += hh_float_value
                if (imp_related and source_code == "3rd-party") or (
                    not imp_related and source_code == "3rd-party-reverse"
                ):
                    hh_dict["third_party_import_kwh"] += hh_float_value
                if (not imp_related and source_code == "3rd-party") or (
                    imp_related and source_code == "3rd-party-reverse"
                ):
                    hh_dict["third_party_export_kwh"] += hh_float_value
                datum = next(data, None)

        hh_dict["displaced_kwh"] = (
            hh_dict["generated_kwh"] - hh_dict["export_kwh"] - hh_dict["parasitic_kwh"]
        )
        hh_dict["used_kwh"] = sum(
            (
                hh_dict["import_kwh"],
                hh_dict["displaced_kwh"],
                hh_dict["third_party_import_kwh"] - hh_dict["third_party_export_kwh"],
            )
        )

    return render_template(
        "em_hh_data.html", site=site, supplies=supplies, hh_data=hh_data
    )


@e.route("/sites/<int:site_id>/energy_management/months")
def site_energy_management_months_get(site_id):
    finish_year = req_int("finish_year")
    finish_month = req_int("finish_month")
    site = Site.get_by_id(g.sess, site_id)

    typs = (
        "imp_grid",
        "imp_3p",
        "exp_grid",
        "exp_3p",
        "used",
        "displaced",
        "imp_gen",
        "exp_gen",
    )

    months = []
    for month_start, month_finish in c_months_u(
        finish_year=finish_year, finish_month=finish_month, months=12
    ):
        month = dict((typ, {"md": 0, "md_date": None, "kwh": 0}) for typ in typs)
        month["start_date"] = month_start
        month["start_date_ct"] = to_ct(month_start)
        months.append(month)

        for hh in site.hh_data(g.sess, month_start, month_finish, exclude_virtual=True):
            for tp in typs:
                if hh[tp] * 2 > month[tp]["md"]:
                    month[tp]["md"] = hh[tp] * 2
                    month[tp]["md_date"] = hh["start_date"]
                month[tp]["kwh"] += hh[tp]

        month["has_site_snags"] = (
            g.sess.query(Snag)
            .filter(
                Snag.site == site,
                Snag.start_date <= month_finish,
                or_(Snag.finish_date == null(), Snag.finish_date > month_start),
            )
            .count()
            > 0
        )

    totals = dict((typ, {"md": 0, "md_date": None, "kwh": 0}) for typ in typs)

    for month in months:
        for typ in typs:
            if month[typ]["md"] > totals[typ]["md"]:
                totals[typ]["md"] = month[typ]["md"]
                totals[typ]["md_date"] = month[typ]["md_date"]
            totals[typ]["kwh"] += month[typ]["kwh"]

    months.append(totals)

    return render_template("em_months.html", site=site, months=months)


@e.route("/sites/<int:site_id>/energy_management/totals")
def em_totals(site_id):
    site = Site.get_by_id(g.sess, site_id)
    print("Calling em totals")

    if "mem_id" in request.values:
        print("found mem id")
        mem_id = req_int("mem_id")
        site_info = chellow.dloads.get_mem_val(mem_id).copy()
        print(f"sit einfo status {site_info.get('status')}")

        status_code = 200 if site_info["status"] == "running" else 286
        print(f"status code {status_code}")
        return make_response(
            render_template("em_totals.html", site=site, site_info=site_info),
            status_code,
        )

    else:
        print("no mem id")
        mem_id = chellow.dloads.get_mem_id()
        chellow.dloads.put_mem_val(mem_id, {"status": "running", "progress": 0})

        if "start_year" in request.values:
            start_date = req_date("start")
        else:
            start_date = None

        args = mem_id, site.id, start_date
        threading.Thread(target=totals_runner, args=args).start()

        return render_template(
            "em_totals.html", site=site, site_info=None, mem_id=mem_id
        )


@e.route("/sites/<int:site_id>/add_e_supply")
def site_add_e_supply_get(site_id):
    try:
        site = Site.get_by_id(g.sess, site_id)
        return render_template("site_add_e_supply.html", site=site)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return render_template("site_add_e_supply.html", site=site)


@e.route("/sites/<int:site_id>/add_e_supply/form")
def site_add_e_supply_form_get(site_id):
    try:
        site = Site.get_by_id(g.sess, site_id)
        ct_now = ct_datetime_now()
        cops = g.sess.query(Cop).order_by(Cop.code)
        comms = g.sess.scalars(select(Comm).order_by(Comm.code))
        dtc_meter_types = g.sess.scalars(
            select(DtcMeterType).order_by(DtcMeterType.code)
        )
        energisation_statuses = g.sess.query(EnergisationStatus).order_by(
            EnergisationStatus.code
        )
        default_energisation_status = EnergisationStatus.get_by_code(g.sess, "E")
        gsp_groups_q = select(GspGroup).order_by(GspGroup.code)
        gsp_groups = g.sess.scalars(gsp_groups_q)
        RateScriptAliasStart = aliased(RateScript)
        RateScriptAliasFinish = aliased(RateScript)
        start_year_str = req_str("start_year")
        if start_year_str == "":
            start_date = to_utc(ct_datetime(ct_now.year, ct_now.month, ct_now.day))
        else:
            start_date = req_date("start")

        mop_contracts = g.sess.scalars(
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .join(
                RateScriptAliasStart,
                Contract.start_rate_script_id == RateScriptAliasStart.id,
            )
            .join(
                RateScriptAliasFinish,
                Contract.finish_rate_script_id == RateScriptAliasFinish.id,
            )
            .where(
                MarketRole.code.in_(MOP_MARKET_ROLE_CODES),
                start_date >= RateScriptAliasStart.start_date,
                RateScriptAliasFinish.finish_date == null(),
            )
            .order_by(Contract.name)
        )
        dc_contracts = g.sess.scalars(
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .join(
                RateScriptAliasStart,
                Contract.start_rate_script_id == RateScriptAliasStart.id,
            )
            .join(
                RateScriptAliasFinish,
                Contract.finish_rate_script_id == RateScriptAliasFinish.id,
            )
            .where(
                MarketRole.code.in_(DC_MARKET_ROLE_CODES),
                start_date >= RateScriptAliasStart.start_date,
                RateScriptAliasFinish.finish_date == null(),
            )
            .order_by(Contract.name)
        )
        supplier_contracts = g.sess.scalars(
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .join(
                RateScriptAliasStart,
                Contract.start_rate_script_id == RateScriptAliasStart.id,
            )
            .join(
                RateScriptAliasFinish,
                Contract.finish_rate_script_id == RateScriptAliasFinish.id,
            )
            .where(
                MarketRole.code == "X",
                start_date >= RateScriptAliasStart.start_date,
                RateScriptAliasFinish.finish_date == null(),
            )
            .order_by(Contract.name)
        ).all()

        sources = g.sess.scalars(select(Source).order_by(Source.code))
        source_id = req_int_none("source_id")
        if source_id is None:
            source = Source.get_by_code(g.sess, "grid")
        else:
            source = Source.get_by_id(g.sess, source_id)
        generator_types = g.sess.query(GeneratorType).order_by(GeneratorType.code)

        dnos = g.sess.scalars(
            select(Party)
            .join(MarketRole)
            .where(MarketRole.code == "R")
            .order_by(Party.dno_code)
        ).all()
        pcs = g.sess.query(Pc).order_by(Pc.code)
        dno_id = req_int_none("dno_id")
        if dno_id is None:
            dno = dnos[0]
        else:
            dno = Party.get_by_id(g.sess, dno_id)

        dno_contract = Contract.get_dno_by_name(g.sess, dno.dno_code)
        dno_rate_script = dno_contract.find_rate_script_at(g.sess, start_date)
        dno_props = dno_rate_script.make_script()
        allowed_gsp_group_codes = list(dno_props.keys())

        gsp_groups = g.sess.scalars(
            select(GspGroup)
            .where(GspGroup.code.in_(allowed_gsp_group_codes))
            .order_by(GspGroup.code)
        )

        eras = (
            g.sess.query(Era)
            .join(SiteEra)
            .filter(SiteEra.site == site)
            .order_by(Era.start_date.desc())
        )
        pc_id = req_int_none("pc_id")
        if pc_id is None:
            pc = Pc.get_by_code(g.sess, "00")
        else:
            pc = Pc.get_by_id(g.sess, pc_id)

        dtc_meter_type_id = req_int_none("dtc_meter_type_id")
        if dtc_meter_type_id is None:
            dtc_meter_type = None
        else:
            dtc_meter_type = DtcMeterType.get_by_id(g.sess, dtc_meter_type_id)

        participant = dno.participant

        if pc.code == "00":
            sscs = None
        else:
            sscs = g.sess.scalars(
                select(Ssc)
                .select_from(MtcSsc)
                .join(Ssc, MtcSsc.ssc_id == Ssc.id)
                .join(MtcLlfcSsc, MtcLlfcSsc.mtc_ssc_id == MtcSsc.id)
                .join(MtcLlfcSscPc)
                .join(MtcParticipant)
                .where(
                    MtcParticipant.participant == participant,
                    MtcLlfcSscPc.pc == pc,
                    start_date >= MtcLlfcSscPc.valid_from,
                    MtcLlfcSscPc.valid_to == null(),
                )
                .distinct()
                .order_by(Ssc.code, Ssc.valid_from.desc())
            ).all()
            ssc_id = req_int_none("ssc_id")
            if ssc_id in {s.id for s in sscs}:
                ssc = Ssc.get_by_id(g.sess, ssc_id)
            else:
                ssc = sscs[0]

        if pc.code == "00":
            mtc_participants = [
                mtc_participant
                for mtc_participant, mtc in g.sess.execute(
                    select(MtcParticipant, Mtc)
                    .join(Mtc)
                    .join(MtcLlfc)
                    .where(MtcParticipant.participant == participant)
                    .order_by(Mtc.code, MtcParticipant.valid_from.desc())
                    .distinct()
                )
            ]
        else:
            mtc_participants = [
                mtc_participant
                for mtc_participant, mtc in g.sess.execute(
                    select(MtcParticipant, Mtc)
                    .select_from(MtcLlfcSscPc)
                    .join(MtcLlfcSsc)
                    .join(MtcSsc)
                    .join(MtcParticipant)
                    .join(Mtc)
                    .where(
                        MtcParticipant.participant == participant,
                        MtcLlfcSscPc.pc == pc,
                        MtcSsc.ssc == ssc,
                        start_date >= MtcLlfcSscPc.valid_from,
                        MtcLlfcSscPc.valid_to == null(),
                    )
                    .distinct()
                    .order_by(Mtc.code, MtcParticipant.valid_from.desc())
                )
            ]

        mtc_participant_id = req_int_none("mtc_participant_id")
        if mtc_participant_id in {m.id for m in mtc_participants}:
            mtc_participant = MtcParticipant.get_by_id(g.sess, mtc_participant_id)
        else:
            mtc_participant = mtc_participants[0]

        if pc.code == "00":
            imp_llfcs = g.sess.scalars(
                select(Llfc)
                .join(MtcLlfc)
                .where(
                    MtcLlfc.mtc_participant == mtc_participant,
                    start_date >= Llfc.valid_from,
                    Llfc.valid_to == null(),
                    Llfc.is_import == true(),
                )
                .order_by(Llfc.code, Llfc.valid_from.desc())
                .distinct()
            )

            exp_llfcs = g.sess.scalars(
                select(Llfc)
                .join(MtcLlfc)
                .where(
                    MtcLlfc.mtc_participant == mtc_participant,
                    start_date >= Llfc.valid_from,
                    Llfc.valid_to == null(),
                    Llfc.is_import == false(),
                )
                .order_by(Llfc.code, Llfc.valid_from.desc())
                .distinct()
            )
        else:
            mtc_ssc = MtcSsc.find_by_values(g.sess, mtc_participant, ssc, start_date)
            imp_llfcs = g.sess.scalars(
                select(Llfc)
                .join(MtcLlfcSsc)
                .join(MtcLlfcSscPc)
                .where(
                    MtcLlfcSsc.mtc_ssc == mtc_ssc,
                    MtcLlfcSscPc.pc == pc,
                    start_date >= MtcLlfcSscPc.valid_from,
                    MtcLlfcSscPc.valid_to == null(),
                    Llfc.is_import == true(),
                )
                .distinct()
                .order_by(Llfc.code, Llfc.valid_from.desc())
            ).all()

            exp_llfcs = g.sess.scalars(
                select(Llfc)
                .join(MtcLlfcSsc)
                .join(MtcLlfcSscPc)
                .where(
                    MtcLlfcSsc.mtc_ssc == mtc_ssc,
                    MtcLlfcSscPc.pc == pc,
                    start_date >= MtcLlfcSscPc.valid_from,
                    MtcLlfcSscPc.valid_to == null(),
                    Llfc.is_import == false(),
                )
                .distinct()
                .order_by(Llfc.code, Llfc.valid_from.desc())
            ).all()

        return render_template(
            "site_add_e_supply_form.html",
            site=site,
            dnos=dnos,
            dno=dno,
            sources=sources,
            source=source,
            generator_types=generator_types,
            gsp_groups=gsp_groups,
            eras=eras,
            energisation_statuses=energisation_statuses,
            default_energisation_status=default_energisation_status,
            mop_contracts=mop_contracts,
            dc_contracts=dc_contracts,
            supplier_contracts=supplier_contracts,
            pcs=pcs,
            pc=pc,
            cops=cops,
            comms=comms,
            sscs=sscs,
            mtc_participants=mtc_participants,
            mtc_participant=mtc_participant,
            start_date=start_date,
            imp_llfcs=imp_llfcs,
            exp_llfcs=exp_llfcs,
            dtc_meter_types=dtc_meter_types,
            dtc_meter_type=dtc_meter_type,
        )
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return render_template(
            "site_add_e_supply_form.html",
            site=site,
            dnos=dnos,
            sources=sources,
            source=source,
            generator_types=generator_types,
            gsp_groups=gsp_groups,
            eras=eras,
            mop_contracts=mop_contracts,
            dc_contracts=dc_contracts,
            supplier_contracts=supplier_contracts,
            pcs=pcs,
            pc=pc,
            cops=cops,
            comms=comms,
            sscs=sscs,
            mtc_participants=mtc_participants,
            mtc_participant=mtc_participant,
            imp_llfcs=imp_llfcs,
            exp_llfcs=exp_llfcs,
        )


@e.route("/sites/<int:site_id>/add_e_supply", methods=["POST"])
def site_add_e_supply_post(site_id):
    try:
        site = Site.get_by_id(g.sess, site_id)
        start_date = req_date("start")
        name = req_str("name")
        source_id = req_int("source_id")
        source = Source.get_by_id(g.sess, source_id)
        gsp_group_id = req_int("gsp_group_id")
        gsp_group = GspGroup.get_by_id(g.sess, gsp_group_id)
        mop_contract_id = req_int("mop_contract_id")
        mop_contract = Contract.get_mop_by_id(g.sess, mop_contract_id)
        dc_contract_id = req_int("dc_contract_id")
        dc_contract = Contract.get_dc_by_id(g.sess, dc_contract_id)
        msn = req_str("msn")
        pc_id = req_int("pc_id")
        pc = Pc.get_by_id(g.sess, pc_id)
        dno_id = req_int("dno_id")
        dno = Party.get_dno_by_id(g.sess, dno_id)
        mtc_participant_id = req_int("mtc_participant_id")
        mtc_participant = MtcParticipant.get_by_id(g.sess, mtc_participant_id)
        cop_id = req_int("cop_id")
        cop = Cop.get_by_id(g.sess, cop_id)
        comm_id = req_int("comm_id")
        comm = Comm.get_by_id(g.sess, comm_id)
        ssc_id = req_int_none("ssc_id")
        ssc = None if ssc_id is None else Ssc.get_by_id(g.sess, ssc_id)
        energisation_status_id = req_int("energisation_status_id")
        energisation_status = EnergisationStatus.get_by_id(
            g.sess, energisation_status_id
        )
        dtc_meter_type_id = req_int_none("dtc_meter_type_id")
        if dtc_meter_type_id is None:
            dtc_meter_type = None
        else:
            dtc_meter_type = DtcMeterType.get_by_id(g.sess, dtc_meter_type_id)

        if "generator_type_id" in request.form:
            generator_type_id = req_int("generator_type_id")
            generator_type = GeneratorType.get_by_id(g.sess, generator_type_id)
        else:
            generator_type = None

        if "imp_mpan_core" in request.form:
            imp_mpan_core_raw = req_str("imp_mpan_core")
            if len(imp_mpan_core_raw) == 0:
                imp_mpan_core = None
            else:
                imp_mpan_core = parse_mpan_core(imp_mpan_core_raw)
        else:
            imp_mpan_core = None

        if imp_mpan_core is None:
            imp_supplier_contract = None
            imp_supplier_account = None
            imp_sc = None
            imp_llfc_code = None
        else:
            imp_supplier_contract_id = req_int("imp_supplier_contract_id")
            imp_supplier_contract = Contract.get_supplier_by_id(
                g.sess, imp_supplier_contract_id
            )
            imp_supplier_account = req_str("imp_supplier_account")
            imp_sc = req_int("imp_sc")
            imp_llfc_id = req_int("imp_llfc_id")
            imp_llfc = Llfc.get_by_id(g.sess, imp_llfc_id)
            imp_llfc_code = imp_llfc.code

        if "exp_mpan_core" in request.form:
            exp_mpan_core_raw = req_str("exp_mpan_core")
            if len(exp_mpan_core_raw) == 0:
                exp_mpan_core = None
            else:
                exp_mpan_core = parse_mpan_core(exp_mpan_core_raw)
        else:
            exp_mpan_core = None

        if exp_mpan_core is None:
            exp_supplier_contract = None
            exp_supplier_account = None
            exp_sc = None
            exp_llfc_code = None
        else:
            exp_supplier_contract_id = req_int("exp_supplier_contract_id")
            exp_supplier_contract = Contract.get_supplier_by_id(
                g.sess, exp_supplier_contract_id
            )
            exp_supplier_account = req_str("exp_supplier_account")
            exp_sc = req_int("exp_sc")
            exp_llfc_id = req_int("exp_llfc_id")
            exp_llfc = Llfc.get_by_id(g.sess, exp_llfc_id)
            exp_llfc_code = exp_llfc.code

        supply = site.insert_e_supply(
            g.sess,
            source,
            generator_type,
            name,
            start_date,
            None,
            gsp_group,
            mop_contract,
            dc_contract,
            msn,
            dno,
            pc,
            mtc_participant.mtc.code,
            cop,
            comm,
            None if ssc is None else ssc.code,
            energisation_status,
            dtc_meter_type,
            imp_mpan_core,
            imp_llfc_code,
            imp_supplier_contract,
            imp_supplier_account,
            imp_sc,
            exp_mpan_core,
            exp_llfc_code,
            exp_supplier_contract,
            exp_supplier_account,
            exp_sc,
        )
        g.sess.commit()
        return chellow_redirect(f"/supplies/{supply.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        sources = g.sess.query(Source).order_by(Source.code)
        generator_types = g.sess.query(GeneratorType).order_by(GeneratorType.code)
        gsp_groups = g.sess.query(GspGroup).order_by(GspGroup.code)
        energisation_statuses = g.sess.query(EnergisationStatus).order_by(
            EnergisationStatus.code
        )
        default_energisation_status = EnergisationStatus.get_by_code(g.sess, "E")
        eras = (
            g.sess.query(Era)
            .join(SiteEra)
            .filter(SiteEra.site == site)
            .order_by(Era.start_date.desc())
        )
        mop_contracts = g.sess.scalars(
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .where(MarketRole.code.in_(MOP_MARKET_ROLE_CODES))
            .order_by(Contract.name)
        )
        dc_contracts = g.sess.scalars(
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .where(MarketRole.code.in_(DC_MARKET_ROLE_CODES))
            .order_by(Contract.name)
        )
        supplier_contracts = g.sess.scalars(
            select(Contract)
            .join(Party)
            .join(MarketRole)
            .where(MarketRole.code == "X")
            .order_by(Contract.name)
        )
        pcs = g.sess.query(Pc).order_by(Pc.code)
        cops = g.sess.query(Cop).order_by(Cop.code)
        comms = g.sess.scalars(select(Comm).order_by(Comm.code))
        return make_response(
            render_template(
                "site_add_e_supply.html",
                site=site,
                sources=sources,
                generator_types=generator_types,
                gsp_groups=gsp_groups,
                energisation_statuses=energisation_statuses,
                default_energisation_status=default_energisation_status,
                eras=eras,
                mop_contracts=mop_contracts,
                dc_contracts=dc_contracts,
                supplier_contracts=supplier_contracts,
                pcs=pcs,
                cops=cops,
                comms=comms,
            ),
            400,
        )


@e.route("/sites/<int:site_id>/hh_data")
def site_hh_data_get(site_id):
    caches = {}
    site = Site.get_by_id(g.sess, site_id)

    start_year = req_int("start_year")
    start_month = req_int("start_month")
    start_date, finish_date = next(
        c_months_u(start_year=start_year, start_month=start_month, months=1)
    )

    supplies = (
        g.sess.query(Supply)
        .join(Era)
        .join(SiteEra)
        .join(Source)
        .filter(
            SiteEra.site == site,
            SiteEra.is_physical == true(),
            Era.start_date <= finish_date,
            or_(Era.finish_date == null(), Era.finish_date >= start_date),
            Source.code != "sub",
        )
        .order_by(Supply.id)
        .distinct()
        .options(joinedload(Supply.source), joinedload(Supply.generator_type))
        .all()
    )

    data = iter(
        g.sess.query(HhDatum)
        .join(Channel)
        .join(Era)
        .filter(
            Channel.channel_type == "ACTIVE",
            Era.supply_id.in_([s.id for s in supplies]),
            HhDatum.start_date >= start_date,
            HhDatum.start_date <= finish_date,
        )
        .order_by(HhDatum.start_date, Era.supply_id)
        .options(
            joinedload(HhDatum.channel)
            .joinedload(Channel.era)
            .joinedload(Era.supply)
            .joinedload(Supply.source)
        )
    )
    datum = next(data, None)

    hh_data = []
    for hh_date in hh_range(caches, start_date, finish_date):
        sups = []
        hh_dict = {
            "start_date": hh_date,
            "supplies": sups,
            "export_kwh": Decimal(0),
            "import_kwh": Decimal(0),
            "parasitic_kwh": Decimal(0),
            "generated_kwh": Decimal(0),
            "third_party_import_kwh": Decimal(0),
            "third_party_export_kwh": Decimal(0),
        }
        hh_data.append(hh_dict)
        for supply in supplies:
            sup_hh = {}
            sups.append(sup_hh)
            while (
                datum is not None
                and datum.start_date == hh_date
                and datum.channel.era.supply_id == supply.id
            ):
                channel = datum.channel
                imp_related = channel.imp_related
                source_code = channel.era.supply.source.code

                prefix = "import_" if imp_related else "export_"
                sup_hh[f"{prefix}kwh"] = datum.value
                sup_hh[f"{prefix}status"] = datum.status

                if not imp_related and source_code in ("grid", "gen-grid"):
                    hh_dict["export_kwh"] += datum.value
                if imp_related and source_code in ("grid", "gen-grid"):
                    hh_dict["import_kwh"] += datum.value
                if (imp_related and source_code == "gen") or (
                    not imp_related and source_code == "gen-grid"
                ):
                    hh_dict["generated_kwh"] += datum.value
                if (not imp_related and source_code == "gen") or (
                    imp_related and source_code == "gen-grid"
                ):
                    hh_dict["parasitic_kwh"] += datum.value
                if (imp_related and source_code == "3rd-party") or (
                    not imp_related and source_code == "3rd-party-reverse"
                ):
                    hh_dict["third_party_import_kwh"] += datum.value
                if (not imp_related and source_code == "3rd-party") or (
                    imp_related and source_code == "3rd-party-reverse"
                ):
                    hh_dict["third_party_export_kwh"] += datum.value
                datum = next(data, None)

        hh_dict["displaced_kwh"] = (
            hh_dict["generated_kwh"] - hh_dict["export_kwh"] - hh_dict["parasitic_kwh"]
        )
        hh_dict["used_kwh"] = sum(
            (
                hh_dict["import_kwh"],
                hh_dict["displaced_kwh"],
                hh_dict["third_party_import_kwh"] - hh_dict["third_party_export_kwh"],
            )
        )

    return render_template(
        "site_hh_data.html",
        site=site,
        supplies=supplies,
        hh_data=hh_data,
        start_date=start_date,
    )


@e.route("/sources")
def sources_get():
    sources = g.sess.query(Source).order_by(Source.code)
    return render_template("sources.html", sources=sources)


@e.route("/sources/<int:source_id>")
def source_get(source_id):
    source = Source.get_by_id(g.sess, source_id)
    return render_template("source.html", source=source)


@e.route("/sscs")
def sscs_get():
    sscs = (
        g.sess.query(Ssc)
        .options(
            joinedload(Ssc.measurement_requirements).joinedload(
                MeasurementRequirement.tpr
            )
        )
        .order_by(Ssc.code)
    )
    return render_template("sscs.html", sscs=sscs)


@e.route("/sscs/<int:ssc_id>")
def ssc_get(ssc_id):
    ssc = Ssc.get_by_id(g.sess, ssc_id)
    return render_template("ssc.html", ssc=ssc)


@e.route("/supplier_contracts/<int:contract_id>/batches/add")
def supplier_batch_add_get(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    batches = g.sess.scalars(
        select(Batch).where(Batch.contract == contract).order_by(Batch.reference.desc())
    )
    next_batch_reference, next_batch_description = contract.get_next_batch_details(
        g.sess
    )
    return render_template(
        "supplier_batch_add.html",
        contract=contract,
        batches=batches,
        next_batch_reference=next_batch_reference,
        next_batch_description=next_batch_description,
    )


@e.route("/supplier_contracts/<int:contract_id>/batches/add", methods=["POST"])
def supplier_batch_add_post(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    try:
        reference = req_str("reference")
        description = req_str("description")
        date_created = req_date("date_created", resolution="microsecond")

        batch = contract.insert_batch(g.sess, reference, description, date_created)
        g.sess.commit()
        return chellow_redirect(f"/supplier_batches/{batch.id}", 303)

    except BadRequest as e:
        flash(e.description)
        g.sess.rollback()
        batches = g.sess.scalars(
            select(Batch)
            .where(Batch.contract == contract)
            .order_by(Batch.reference.desc())
        )
        return make_response(
            render_template(
                "supplier_batch_add.html", contract=contract, batches=batches
            ),
            400,
        )


@e.route("/supplier_contracts/<int:contract_id>/batches")
def supplier_batches_get(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    importer_ids = sorted(
        chellow.e.bill_importer.get_bill_import_ids_contract(contract), reverse=True
    )
    batches = g.sess.execute(
        select(
            Batch,
            func.count(Bill.id),
            func.coalesce(func.sum(Bill.net), 0),
            func.coalesce(func.sum(Bill.vat), 0),
            func.coalesce(func.sum(Bill.gross), 0),
            func.coalesce(func.sum(Bill.kwh), 0),
        )
        .join(Bill, isouter=True)
        .where(Batch.contract == contract)
        .group_by(Batch.id)
        .order_by(Batch.reference.desc())
    )
    return render_template(
        "supplier_batches.html",
        contract=contract,
        batches=batches,
        importer_ids=importer_ids,
    )


@e.route("/supplier_contracts/<int:contract_id>/batches/edit")
def supplier_batches_edit_get(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    return render_template("supplier_batches_edit.html", contract=contract)


@e.route("/supplier_contracts/<int:contract_id>/batches/edit", methods=["POST"])
def supplier_batches_edit_post(contract_id):
    try:
        contract = Contract.get_supplier_by_id(g.sess, contract_id)
        for batch in g.sess.scalars(select(Batch).where(Batch.contract == contract)):
            if len(batch.files) > 0:
                g.sess.execute(delete(Bill).where(Bill.batch == batch))
                g.sess.commit()
        import_id = chellow.e.bill_importer.start_bill_import_contract(contract)
        return hx_redirect(f"/supplier_bill_imports/{import_id}")
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_batches_edit.html", contract=contract),
            400,
        )


@e.route("/supplier_batches/<int:batch_id>")
def supplier_batch_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    num_bills = sum_net_gbp = sum_vat_gbp = sum_gross_gbp = sum_kwh = 0
    vat_breakdown = {}

    try:

        bills = (
            g.sess.execute(
                select(Bill)
                .where(Bill.batch == batch)
                .order_by(Bill.reference)
                .options(joinedload(Bill.bill_type))
            )
            .scalars()
            .all()
        )
        for bill in bills:
            num_bills += 1
            sum_net_gbp += bill.net
            sum_vat_gbp += bill.vat
            sum_gross_gbp += bill.gross
            sum_kwh += bill.kwh

            try:
                bd = bill.bd

                if "vat" in bd:
                    for vat_percentage, vat_vals in bd["vat"].items():
                        try:
                            vbd = vat_breakdown[vat_percentage]
                        except KeyError:
                            vbd = vat_breakdown[vat_percentage] = defaultdict(int)

                        vbd["vat"] += vat_vals["vat"]
                        vbd["net"] += vat_vals["net"]
            except ZishException as e:
                raise BadRequest(f"Problem with bill {bill.id}") from e

        config_contract = Contract.get_non_core_by_name(g.sess, "configuration")
        properties = config_contract.make_properties()
        if "batch_reports" in properties:
            batch_reports = []
            for report_id in properties["batch_reports"]:
                batch_reports.append(Report.get_by_id(g.sess, report_id))
        else:
            batch_reports = None

        importer_ids = sorted(
            chellow.e.bill_importer.get_bill_import_ids(batch), reverse=True
        )
        report_runs = g.sess.scalars(
            select(ReportRun)
            .where(
                ReportRun.state == "finished",
                ReportRun.title == f"_batch_{batch.reference}",
            )
            .order_by(ReportRun.date_created.desc())
        )
        return render_template(
            "supplier_batch.html",
            batch=batch,
            bills=bills,
            batch_reports=batch_reports,
            num_bills=num_bills,
            sum_net_gbp=sum_net_gbp,
            sum_vat_gbp=sum_vat_gbp,
            sum_gross_gbp=sum_gross_gbp,
            sum_kwh=sum_kwh,
            vat_breakdown=vat_breakdown,
            importer_ids=importer_ids,
            report_runs=report_runs,
        )
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template(
                "supplier_batch.html",
                batch=batch,
                num_bills=num_bills,
                sum_net_gbp=sum_net_gbp,
                sum_vat_gbp=sum_vat_gbp,
                vat_breakdown=vat_breakdown,
                sum_gross_gbp=sum_gross_gbp,
                sum_kwh=sum_kwh,
            ),
            400,
        )


@e.route("/supplier_batches/<int:batch_id>/edit")
def supplier_batch_edit_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    return render_template("supplier_batch_edit.html", batch=batch)


@e.route("/supplier_batches/<int:batch_id>/edit", methods=["DELETE"])
def supplier_batch_edit_delete(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        contract_id = batch.contract.id
        batch.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/supplier_contracts/{contract_id}/batches", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_batch_edit.html", batch=batch), 400
        )


@e.route("/supplier_batches/<int:batch_id>/edit", methods=["POST"])
def supplier_batch_edit_post(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        reference = req_str("reference")
        description = req_str("description")
        date_created = req_date("date_created", resolution="microsecond")
        batch.update(g.sess, reference, description, date_created)
        g.sess.commit()
        return chellow_redirect(f"/supplier_batches/{batch.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_batch_edit.html", batch=batch), 400
        )


@e.route("/supplier_batches/<int:batch_id>", methods=["POST"])
def supplier_batch_post(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        if "import_bills" in request.values:
            import_id = chellow.e.bill_importer.start_bill_import(batch)
            return hx_redirect(f"/supplier_bill_imports/{import_id}")
        elif "delete_bills" in request.values:
            g.sess.query(Bill).filter(Bill.batch_id == batch.id).delete(False)
            g.sess.commit()
            return hx_redirect(f"/supplier_batches/{batch.id}")
        elif "delete_import_bills" in request.values:
            g.sess.execute(delete(Bill).where(Bill.batch == batch))
            g.sess.commit()
            import_id = chellow.e.bill_importer.start_bill_import(batch)
            return hx_redirect(f"/supplier_bill_imports/{import_id}")
    except BadRequest as e:
        flash(e.description)
        importer_ids = sorted(
            chellow.e.bill_importer.get_bill_import_ids(batch), reverse=True
        )
        parser_names = chellow.e.bill_importer.find_parser_names()
        return make_response(
            render_template(
                "supplier_batch.html",
                batch=batch,
                importer_ids=importer_ids,
                parser_names=parser_names,
            ),
            400,
        )


@e.route("/supplier_batches/<int:batch_id>/upload_file")
def supplier_batch_upload_file_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    parser_names = chellow.e.bill_importer.find_parser_names()
    bf = (
        g.sess.query(BatchFile)
        .join(Batch)
        .filter(Batch.contract == batch.contract)
        .order_by(BatchFile.upload_timestamp.desc())
        .first()
    )
    default_parser_name = bf.parser_name if bf is not None else None

    return render_template(
        "supplier_batch_upload_file.html",
        batch=batch,
        parser_names=parser_names,
        default_parser_name=default_parser_name,
    )


@e.route("/supplier_batches/<int:batch_id>/upload_file", methods=["POST"])
def supplier_batch_upload_file_post(batch_id):
    batch = None
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        file_item = request.files["import_file"]
        parser_name = req_str("parser_name")

        filename = file_item.filename
        if filename == "":
            raise BadRequest("No file selected")

        batch_file = batch.insert_file(
            g.sess, filename, file_item.stream.read(), parser_name
        )
        g.sess.commit()
        return chellow_redirect(
            f"/supplier_batches/{batch.id}#batch_file_{batch_file.id}", 303
        )
    except BadRequest as e:
        flash(e.description)
        parser_names = chellow.bill_importer.find_parser_names()
        return make_response(
            render_template(
                "supplier_batch_upload_file.html",
                batch=batch,
                parser_names=parser_names,
            ),
            400,
        )


@e.route("/supplier_batch_files/<int:file_id>")
def supplier_batch_file_get(file_id):
    batch_file = BatchFile.get_by_id(g.sess, file_id)
    return render_template("supplier_batch_file.html", batch_file=batch_file)


@e.route("/supplier_batch_files/<int:file_id>/download")
def supplier_batch_file_download_get(file_id):
    batch_file = BatchFile.get_by_id(g.sess, file_id)

    output = make_response(batch_file.data)
    output.headers["Content-Disposition"] = (
        f'attachment; filename="{batch_file.filename}"'
    )
    output.headers["Content-type"] = "application/octet-stream"
    return output


@e.route("/supplier_batch_files/<int:file_id>/edit")
def supplier_batch_file_edit_get(file_id):
    batch_file = BatchFile.get_by_id(g.sess, file_id)
    parser_names = chellow.e.bill_importer.find_parser_names()
    return render_template(
        "supplier_batch_file_edit.html",
        batch_file=batch_file,
        parser_names=parser_names,
    )


@e.route("/supplier_batch_files/<int:file_id>/edit", methods=["POST"])
def supplier_batch_file_edit_post(file_id):
    batch_file = None
    try:
        batch_file = BatchFile.get_by_id(g.sess, file_id)

        if "delete" in request.values:
            batch_id = batch_file.batch.id
            batch_file.delete(g.sess)
            g.sess.commit()
            flash("Deletion successful")
            return chellow_redirect(f"/supplier_batches/{batch_id}", 303)

        else:
            parser_name = req_str("parser_name")
            batch_file.update(parser_name)
            g.sess.commit()
            flash("Update successful")
            return chellow_redirect(f"/supplier_batch_files/{batch_file.id}", 303)

    except BadRequest as e:
        flash(e.description)
        parser_names = chellow.bill_importer.find_parser_names()
        return make_response(
            render_template(
                "supplier_batch_file_edit.html",
                batch_file=batch_file,
                parser_names=parser_names,
            ),
            400,
        )


@e.route("/supplier_batches/<int:batch_id>/add_bill")
def supplier_bill_add_get(batch_id):
    batch = Batch.get_by_id(g.sess, batch_id)
    bill_types = g.sess.query(BillType).order_by(BillType.code)
    supply = start_date = account = None
    normal_bill_type_id = (
        g.sess.query(BillType.id).filter(BillType.code == "N").scalar()
    )
    try:
        if "mpan_core" in request.values:
            mpan_core_raw = req_str("mpan_core")
            mpan_core = mpan_core_raw.strip()
            supply = Supply.get_by_mpan_core(g.sess, mpan_core)
            latest_bill = g.sess.scalars(
                select(Bill)
                .join(Batch)
                .join(Contract)
                .join(Party)
                .join(MarketRole)
                .where(Bill.supply == supply, MarketRole.code == "X")
                .order_by(Bill.start_date.desc())
            ).first()
            if latest_bill is not None:
                start_date = latest_bill.finish_date + HH
                account = latest_bill.account
        return render_template(
            "supplier_bill_add.html",
            batch=batch,
            bill_types=bill_types,
            start_date=start_date,
            account=account,
            supply=supply,
            normal_bill_type_id=normal_bill_type_id,
        )
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return make_response(
            render_template(
                "supplier_bill_add.html",
                batch=batch,
                bill_types=bill_types,
                supply=supply,
                start_date=start_date,
                account=account,
                normal_bill_type_id=normal_bill_type_id,
            ),
            400,
        )


@e.route("/supplier_batches/<int:batch_id>/add_bill", methods=["POST"])
def supplier_bill_add_post(batch_id):
    try:
        batch = Batch.get_by_id(g.sess, batch_id)
        mpan_core = req_str("mpan_core")
        mpan_core = parse_mpan_core(mpan_core)
        account = req_str("account")
        reference = req_str("reference")
        issue_date = req_date("issue")
        start_date = req_hh_date("start")
        finish_date = req_hh_date("finish")
        if finish_date > utc_datetime_now():
            raise BadRequest("The finish date can't be in the future.")
        kwh = req_decimal("kwh")
        net = req_decimal("net")
        vat = req_decimal("vat")
        gross = req_decimal("gross")
        bill_type_id = req_int("bill_type_id")
        bill_type = BillType.get_by_id(g.sess, bill_type_id)
        breakdown = req_zish("breakdown")
        bill_type = BillType.get_by_id(g.sess, bill_type_id)
        bill = batch.insert_bill(
            g.sess,
            account,
            reference,
            issue_date,
            start_date,
            finish_date,
            kwh,
            net,
            vat,
            gross,
            bill_type,
            breakdown,
            Supply.get_by_mpan_core(g.sess, mpan_core),
        )
        g.sess.commit()
        return chellow_redirect(f"/supplier_bills/{bill.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        bill_types = g.sess.query(BillType).order_by(BillType.code)
        bills = g.sess.query(Bill).filter(Bill.batch == batch).order_by(Bill.start_date)
        return make_response(
            render_template(
                "supplier_bill_add.html",
                batch=batch,
                bill_types=bill_types,
                bills=bills,
            ),
            400,
        )


@e.route("/supplier_bill_imports/<int:import_id>")
def supplier_bill_import_get(import_id):
    importer = chellow.e.bill_importer.get_bill_import(import_id)
    fields = {}
    if importer is not None:
        imp_fields = importer.make_fields()
        if "successful_bills" in imp_fields and len(imp_fields["successful_bills"]) > 0:
            fields["successful_max_registers"] = max(
                len(bill["reads"]) for bill in imp_fields["successful_bills"]
            )
        if "failed_bills" in imp_fields and len(imp_fields["failed_bills"]) > 0:
            fields["failed_max_registers"] = max(
                len(bill["reads"]) for bill in imp_fields["failed_bills"]
            )
        fields.update(imp_fields)
        fields["status"] = importer.status()

    if importer.batch_id is not None:
        batch = Batch.get_by_id(g.sess, importer.batch_id)
        return render_template(
            "supplier_bill_import.html", batch=batch, importer=importer, **fields
        )
    elif importer.contract_id is not None:
        contract = Contract.get_supplier_by_id(g.sess, importer.contract_id)
        return render_template(
            "supplier_bill_import_contract.html",
            contract=contract,
            importer=importer,
            **fields,
        )


@e.route("/supplier_bills/<int:bill_id>")
def supplier_bill_get(bill_id):
    bill = Bill.get_by_id(g.sess, bill_id)
    register_reads = g.sess.scalars(
        select(RegisterRead)
        .where(RegisterRead.bill == bill)
        .order_by(RegisterRead.present_date.desc())
    )

    rate_scripts = g.sess.scalars(
        select(RateScript).where(
            RateScript.contract == bill.batch.contract,
            RateScript.start_date <= bill.finish_date,
            or_(
                RateScript.finish_date == null(),
                RateScript.finish_date >= bill.start_date,
            ),
        )
    ).all()
    elements = g.sess.scalars(
        select(Element).where(Element.bill == bill).order_by(Element.name)
    )
    fields = {
        "bill": bill,
        "register_reads": register_reads,
        "rate_scripts": rate_scripts,
        "elements": elements,
    }
    try:
        breakdown_dict = loads(bill.breakdown)
        fields["vat_breakdown"] = breakdown_dict.get("vat", {})

        raw_lines = []
        for key in ("raw_lines", "raw-lines", "vat"):
            try:
                raw_lines += breakdown_dict[key]
                del breakdown_dict[key]
            except KeyError:
                pass

        rows = set()
        columns = set()
        grid = defaultdict(dict)

        for k, v in tuple(breakdown_dict.items()):
            if k.endswith("-gbp"):
                columns.add("gbp")
                row_name = k[:-4]
                rows.add(row_name)
                grid[row_name]["gbp"] = v
                del breakdown_dict[k]

        for k, v in tuple(breakdown_dict.items()):
            for row_name in sorted(list(rows), key=len, reverse=True):
                if k.startswith(row_name + "-"):
                    col_name = k[len(row_name) + 1 :]
                    columns.add(col_name)
                    grid[row_name][col_name] = csv_make_val(v)
                    del breakdown_dict[k]
                    break

        for k, v in breakdown_dict.items():
            pair = k.split("-")
            row_name = "-".join(pair[:-1])
            column_name = pair[-1]
            rows.add(row_name)
            columns.add(column_name)
            grid[row_name][column_name] = csv_make_val(v)

        column_list = sorted(list(columns))
        for rate_name in [col for col in column_list if col.endswith("rate")]:
            column_list.remove(rate_name)
            column_list.append(rate_name)

        if "gbp" in column_list:
            column_list.remove("gbp")
            column_list.append("gbp")

        row_list = sorted(list(rows))
        fields.update(
            {
                "raw_lines": raw_lines,
                "row_list": row_list,
                "column_list": column_list,
                "grid": grid,
            }
        )
    except SyntaxError:
        pass
    return render_template("supplier_bill.html", **fields)


@e.route("/supplier_bills/<int:bill_id>/edit")
def supplier_bill_edit_get(bill_id):
    bill_types = g.sess.query(BillType).order_by(BillType.code).all()
    bill = Bill.get_by_id(g.sess, bill_id)
    return render_template("supplier_bill_edit.html", bill=bill, bill_types=bill_types)


@e.route("/supplier_bills/<int:bill_id>/edit", methods=["POST"])
def supplier_bill_edit_post(bill_id):
    try:
        bill = Bill.get_by_id(g.sess, bill_id)
        if "delete" in request.values:
            batch = bill.batch
            bill.delete(g.sess)
            g.sess.commit()
            return chellow_redirect(f"/supplier_batches/{batch.id}", 303)
        else:
            account = req_str("account")
            reference = req_str("reference")
            issue_date = req_date("issue")
            start_date = req_date("start")
            finish_date = req_date("finish")
            kwh = req_decimal("kwh")
            net = req_decimal("net")
            vat = req_decimal("vat")
            gross = req_decimal("gross")
            type_id = req_int("bill_type_id")
            breakdown = req_zish("breakdown")
            bill_type = BillType.get_by_id(g.sess, type_id)

            bill.update(
                account,
                reference,
                issue_date,
                start_date,
                finish_date,
                kwh,
                net,
                vat,
                gross,
                bill_type,
                breakdown,
            )
            g.sess.commit()
            return chellow_redirect(f"/supplier_bills/{bill.id}", 303)
    except BadRequest as e:
        flash(e.description)
        bill_types = g.sess.query(BillType).order_by(BillType.code).all()
        return make_response(
            render_template(
                "supplier_bill_edit.html", bill=bill, bill_types=bill_types
            ),
            400,
        )


@e.route("/supplier_contracts/<int:contract_id>/edit")
def supplier_contract_edit_get(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    parties = (
        g.sess.query(Party)
        .join(MarketRole)
        .join(Participant)
        .filter(MarketRole.code == "X")
        .order_by(Participant.code)
        .all()
    )
    return render_template(
        "supplier_contract_edit.html", contract=contract, parties=parties
    )


@e.route("/supplier_contracts/<int:contract_id>/edit", methods=["DELETE"])
def supplier_contract_edit_delete(contract_id):
    try:
        contract = Contract.get_supplier_by_id(g.sess, contract_id)
        contract.delete(g.sess)
        g.sess.commit()
        return hx_redirect("/supplier_contracts", 303)
    except BadRequest as e:
        g.sess.rollback()
        description = e.description
        flash(description)
        parties = (
            g.sess.query(Party)
            .join(MarketRole)
            .join(Participant)
            .filter(MarketRole.code == "X")
            .order_by(Participant.code)
            .all()
        )
        return make_response(
            render_template(
                "supplier_contract_edit.html", contract=contract, parties=parties
            ),
            400,
        )


@e.route("/supplier_contracts/<int:contract_id>/edit", methods=["POST"])
def supplier_contract_edit_post(contract_id):
    try:
        contract = Contract.get_supplier_by_id(g.sess, contract_id)
        party_id = req_int("party_id")
        party = Party.get_by_id(g.sess, party_id)
        name = req_str("name")
        charge_script = req_str("charge_script")
        properties = req_zish("properties")
        contract.update(name, party, charge_script, properties)
        g.sess.commit()
        return chellow_redirect(f"/supplier_contracts/{contract.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        description = e.description
        flash(description)
        parties = (
            g.sess.query(Party)
            .join(MarketRole)
            .join(Participant)
            .filter(MarketRole.code == "X")
            .order_by(Participant.code)
            .all()
        )
        return make_response(
            render_template(
                "supplier_contract_edit.html", contract=contract, parties=parties
            ),
            400,
        )


@e.route("/supplier_bills/<int:bill_id>/add_element")
def supplier_element_add_get(bill_id):
    bill = Bill.get_by_id(g.sess, bill_id)

    return render_template("supplier_element_add.html", bill=bill)


@e.route("/supplier_bills/<int:bill_id>/add_element", methods=["POST"])
def supplier_element_add_post(bill_id):
    try:
        bill = Bill.get_by_id(g.sess, bill_id)
        name = req_str("name")
        start_date = req_date("start")
        finish_date = req_date("finish")
        net = req_decimal("net")
        breakdown = req_zish("breakdown")

        element = bill.insert_element(
            g.sess, name, start_date, finish_date, net, breakdown
        )
        g.sess.commit()
        return chellow_redirect(f"/supplier_elements/{element.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_element_add.html", bill=bill), 400
        )


@e.route("/supplier_elements/<int:element_id>")
def supplier_element_get(element_id):
    element = Element.get_by_id(g.sess, element_id)
    return render_template("supplier_element.html", element=element)


@e.route("/supplier_elements/<int:element_id>/edit")
def supplier_element_edit_get(element_id):
    element = Element.get_by_id(g.sess, element_id)
    return render_template("supplier_element_edit.html", element=element)


@e.route("/supplier_elements/<int:element_id>/edit", methods=["POST"])
def supplier_element_edit_post(element_id):
    try:
        element = Element.get_by_id(g.sess, element_id)
        name = req_str("name")
        start_date = req_date("start")
        finish_date = req_date("finish")
        net = req_decimal("net")
        breakdown = req_zish("breakdown")

        element.update(name, start_date, finish_date, net, breakdown)
        g.sess.commit()
        return chellow_redirect(f"/supplier_elements/{element.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_element_edit.html", element=element), 400
        )


@e.route("/supplier_elements/<int:element_id>/edit", methods=["DELETE"])
def supplier_element_edit_delete(element_id):
    try:
        element = Element.get_by_id(g.sess, element_id)
        bill = element.bill
        element.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/supplier_bills/{bill.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_element_edit.html", element=element), 400
        )


@e.route("/supplier_contracts/<int:contract_id>/issues")
def supplier_issues_get(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    issues = g.sess.scalars(
        select(Issue)
        .where(Issue.contract == contract)
        .order_by(Issue.is_open.desc(), Issue.date_created)
    )
    bundles = make_issue_bundles(g.sess, issues)
    return render_template(
        "supplier_issues.html", contract=contract, issue_bundles=bundles
    )


@e.route("/supplier_contracts/<int:contract_id>/add_issue")
def supplier_issue_add_get(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    if "supply_id" in request.values:
        supply_id = req_int("supply_id")
        supply = Supply.get_by_id(g.sess, supply_id)
    else:
        supply = None

    return render_template("supplier_issue_add.html", contract=contract, supply=supply)


@e.route("/supplier_contracts/<int:contract_id>/add_issue", methods=["POST"])
def supplier_issue_add_post(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    try:
        subject = req_str("subject")

        now = utc_datetime_now()
        properties = {"subject": subject, "owner_id": g.user.id}
        if "supply_id" in request.values:
            properties["supply_ids"] = [req_int("supply_id")]
        issue = contract.insert_issue(g.sess, now, properties)
        g.sess.commit()
        return chellow_redirect(f"/supplier_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_issue_add.html", contract=contract), 400
        )


@e.route("/supplier_issues/<int:issue_id>")
def supplier_issue_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    issue_bundle = make_issue_bundle(g.sess, issue)
    return render_template("supplier_issue.html", issue_bundle=issue_bundle)


@e.route("/supplier_issues/<int:issue_id>/edit")
def supplier_issue_edit_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    users = g.sess.scalars(
        select(User)
        .join(UserRole)
        .where(UserRole.code == "editor")
        .order_by(User.username)
    )
    return render_template("supplier_issue_edit.html", issue=issue, users=users)


@e.route("/supplier_issues/<int:issue_id>/edit", methods=["POST"])
def supplier_issue_edit_post(issue_id):
    try:
        issue = Issue.get_by_id(g.sess, issue_id)
        date_created = req_date("date_created", resolution="minute")
        is_open = req_checkbox("is_open")
        owner_id = req_int("owner_id")
        subject = req_str("subject")
        props = issue.properties
        props["owner_id"] = owner_id
        props["subject"] = subject
        issue.update(date_created, is_open, props)
        g.sess.commit()
        return chellow_redirect(f"/supplier_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_issue_edit.html", issue=issue), 400
        )


@e.route("/supplier_issues/<int:issue_id>/edit", methods=["DELETE"])
def supplier_issue_edit_delete(issue_id):
    try:
        issue = Issue.get_by_id(g.sess, issue_id)
        contract = issue.contract
        issue.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/supplier_contracts/{contract.id}/issues", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_issue_edit.html", issue=issue), 400
        )


@e.route("/supplier_issues/<int:issue_id>/attach_supply")
def supplier_issue_attach_supply_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    return render_template("supplier_issue_attach_supply.html", issue=issue)


@e.route("/supplier_issues/<int:issue_id>/attach_supply", methods=["POST"])
def supplier_issue_attach_supply_post(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    try:
        mpan_core_str = req_str("mpan_core")
        mpan_core = parse_mpan_core(mpan_core_str)
        supply = Supply.get_by_mpan_core(g.sess, mpan_core)

        issue.attach_supply(supply)
        g.sess.commit()
        return chellow_redirect(f"/supplier_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_issue_attach_supply.html", issue=issue), 400
        )


@e.route("/supplier_issues/<int:issue_id>/add_entry")
def supplier_entry_add_get(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    return render_template("supplier_entry_add.html", issue=issue)


@e.route("/supplier_issues/<int:issue_id>/add_entry", methods=["POST"])
def supplier_entry_add_post(issue_id):
    issue = Issue.get_by_id(g.sess, issue_id)
    try:
        markdown = req_markdown("markdown")

        issue.add_entry(g.sess, markdown)
        g.sess.commit()
        return chellow_redirect(f"/supplier_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_entry_add.html", issue=issue), 400
        )


@e.route("/supplier_entries/<int:entry_id>/edit")
def supplier_entry_edit_get(entry_id):
    entry = IssueEntry.get_by_id(g.sess, entry_id)
    return render_template("supplier_entry_edit.html", entry=entry)


@e.route("/supplier_entries/<int:entry_id>/edit", methods=["POST"])
def supplier_entry_edit_post(entry_id):
    entry = IssueEntry.get_by_id(g.sess, entry_id)
    try:
        markdown = req_markdown("markdown")
        timestamp = req_date("timestamp")

        entry.update(timestamp, markdown)
        g.sess.commit()
        return chellow_redirect(f"/supplier_issues/{entry.issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_entry_edit.html", entry=entry), 400
        )


@e.route("/supplier_entries/<int:entry_id>/edit", methods=["DELETE"])
def supplier_entry_edit_delete(entry_id):
    try:
        entry = IssueEntry.get_by_id(g.sess, entry_id)
        issue = entry.issue
        entry.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/supplier_issues/{issue.id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supplier_entry_edit.html", entry=entry), 400
        )


@e.route("/supplier_rate_scripts/<int:rate_script_id>")
def supplier_rate_script_get(rate_script_id):
    rate_script = RateScript.get_supplier_by_id(g.sess, rate_script_id)
    contract = rate_script.contract
    next_rate_script = (
        g.sess.query(RateScript)
        .filter(
            RateScript.contract == contract,
            RateScript.start_date > rate_script.start_date,
        )
        .order_by(RateScript.start_date)
        .first()
    )
    previous_rate_script = (
        g.sess.query(RateScript)
        .filter(
            RateScript.contract == contract,
            RateScript.start_date < rate_script.start_date,
        )
        .order_by(RateScript.start_date.desc())
        .first()
    )
    return render_template(
        "supplier_rate_script.html",
        previous_rate_script=previous_rate_script,
        next_rate_script=next_rate_script,
        rate_script=rate_script,
    )


@e.route("/supplier_rate_scripts/<int:rate_script_id>/edit")
def supplier_rate_script_edit_get(rate_script_id):
    rate_script = RateScript.get_supplier_by_id(g.sess, rate_script_id)
    rs_example_func = contract_func({}, rate_script.contract, "rate_script_example")
    rs_example = None if rs_example_func is None else rs_example_func()
    return render_template(
        "supplier_rate_script_edit.html",
        supplier_rate_script=rate_script,
        rate_script_example=rs_example,
    )


@e.route("/supplier_rate_scripts/<int:rate_script_id>/edit", methods=["DELETE"])
def supplier_rate_script_edit_delete(rate_script_id):
    try:
        rate_script = RateScript.get_supplier_by_id(g.sess, rate_script_id)
        contract = rate_script.contract
        contract.delete_rate_script(g.sess, rate_script)
        g.sess.commit()
        return hx_redirect(f"/supplier_contracts/{contract.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return make_response(
            render_template(
                "supplier_rate_script_edit.html", supplier_rate_script=rate_script
            ),
            400,
        )


@e.route("/supplier_rate_scripts/<int:rate_script_id>/edit", methods=["POST"])
def supplier_rate_script_edit_post(rate_script_id):
    try:
        rate_script = RateScript.get_supplier_by_id(g.sess, rate_script_id)
        contract = rate_script.contract
        script = req_zish("script")
        start_date = req_date("start")
        has_finished = req_checkbox("has_finished")
        finish_date = req_date("finish") if has_finished else None
        contract.update_rate_script(
            g.sess, rate_script, start_date, finish_date, script
        )
        g.sess.commit()
        return chellow_redirect(f"/supplier_rate_scripts/{rate_script.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        return make_response(
            render_template(
                "supplier_rate_script_edit.html", supplier_rate_script=rate_script
            ),
            400,
        )


@e.route("/supplier_contracts")
def supplier_contracts_get():
    contracts_q = (
        select(Contract)
        .join(Party)
        .join(MarketRole)
        .join(Contract.finish_rate_script)
        .where(MarketRole.code == "X")
        .order_by(Contract.name)
    )
    ongoing_contracts = g.sess.scalars(
        contracts_q.where(RateScript.finish_date == null())
    )
    ended_contracts = g.sess.scalars(
        contracts_q.where(RateScript.finish_date != null())
    )
    return render_template(
        "supplier_contracts.html",
        ongoing_supplier_contracts=ongoing_contracts,
        ended_supplier_contracts=ended_contracts,
    )


@e.route("/supplier_contracts/add", methods=["POST"])
def supplier_contract_add_post():
    try:
        party_id = req_int("party_id")
        party = Party.get_by_id(g.sess, party_id)
        name = req_str("name")
        start_date = req_date("start")
        charge_script = req_str("charge_script")
        properties = req_zish("properties")
        contract = party.insert_contract(
            g.sess, name, charge_script, properties, start_date, None, {}
        )
        g.sess.commit()
        return chellow_redirect(f"/supplier_contracts/{contract.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        contracts = (
            g.sess.query(Contract)
            .join(MarketRole)
            .filter(MarketRole.code == "X")
            .order_by(Contract.name)
        )
        parties = g.sess.scalars(
            select(Party)
            .join(MarketRole)
            .where(MarketRole.code == "X")
            .order_by(Party.name)
        )
        return make_response(
            render_template(
                "supplier_contract_add.html", contracts=contracts, parties=parties
            ),
            400,
        )


@e.route("/supplier_contracts/add")
def supplier_contract_add_get():
    contracts = g.sess.scalars(
        select(Contract)
        .join(Party)
        .join(MarketRole)
        .where(MarketRole.code == "X")
        .order_by(Contract.name)
    )
    parties = g.sess.scalars(
        select(Party)
        .join(MarketRole)
        .join(Participant)
        .where(MarketRole.code == "X")
        .order_by(Participant.code)
    )
    return render_template(
        "supplier_contract_add.html", contracts=contracts, parties=parties
    )


@e.route("/supplier_contracts/<int:contract_id>")
def supplier_contract_get(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    rs_example_func = contract_func({}, contract, "rate_script_example")
    rs_example = None if rs_example_func is None else rs_example_func()
    rate_scripts = (
        g.sess.query(RateScript)
        .filter(RateScript.contract == contract)
        .order_by(RateScript.start_date.desc())
        .all()
    )
    now = utc_datetime_now()
    month_start, month_finish = list(
        c_months_u(finish_year=now.year, finish_month=now.month, months=2)
    )[0]

    return render_template(
        "supplier_contract.html",
        contract=contract,
        month_start=month_start,
        month_finish=month_finish,
        rate_scripts=rate_scripts,
        rate_script_example=rs_example,
        now=now,
    )


@e.route("/supplier_contracts/<int:contract_id>/test")
def supplier_contract_test_get(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    tester = chellow.testing.get_single_tester_contract(contract_id)
    return render_template(
        "supplier_contract_test.html", contract=contract, tester=tester
    )


@e.route("/supplier_contracts/<int:contract_id>/test", methods=["POST"])
def supplier_contract_test_post(contract_id):
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    chellow.testing.run_single_tester_contract(contract_id)
    return redirect(f"/e/supplier_contracts/{contract.id}/test", 303)


@e.route("/supplier_contracts/<int:contract_id>/add_rate_script")
def supplier_rate_script_add_get(contract_id):
    now_ct = ct_datetime_now()
    initial_date = to_utc(ct_datetime(now_ct.year, now_ct.month))
    contract = Contract.get_supplier_by_id(g.sess, contract_id)
    return render_template(
        "supplier_rate_script_add.html", contract=contract, initial_date=initial_date
    )


@e.route("/supplier_contracts/<int:contract_id>/add_rate_script", methods=["POST"])
def supplier_rate_script_add_post(contract_id):
    try:
        contract = Contract.get_supplier_by_id(g.sess, contract_id)
        start_date = req_date("start")
        rate_script = contract.insert_rate_script(g.sess, start_date, {})
        g.sess.commit()
        return chellow_redirect(f"/supplier_rate_scripts/{rate_script.id}", 303)
    except BadRequest as e:
        flash(e.description)
        now = utc_datetime_now()
        initial_date = utc_datetime(now.year, now.month)
        return render_template(
            "supplier_rate_script_add.html",
            now=now,
            contract=contract,
            initial_date=initial_date,
        )


@e.route("/supplies/<int:supply_id>", methods=["POST"])
def supply_post(supply_id):
    try:
        supply = Supply.get_by_id(g.sess, supply_id)

        if "new_msn" in request.form:
            start_date_str = req_str("start_date")
            start_date = parse_date(start_date_str)
            if start_date is None:
                raise BadRequest("The date of the MSN change is blank.")

            msn = req_str("msn")
            msg = ""
            era = supply.find_era_at(g.sess, start_date)
            if era is not None and era.start_date != start_date:
                era = supply.insert_era_at(g.sess, start_date)
                g.sess.commit()
            for era in supply.find_eras(g.sess, start_date, None):
                if era.msn == msn:
                    msg += (
                        f"The era at {date_format(era.start_date)} already has the "
                        f"MSN {msn}. "
                    )
                else:
                    era.msn = msn

                    g.sess.commit()
                    msg += (
                        f"The era at {date_format(era.start_date)} has been "
                        f"successfully updated with the MSN {msn}. "
                    )
            flash(msg)

        if "new_llfc" in request.form:
            start_date_str = req_str("start_date")
            start_date = parse_date(start_date_str)
            if start_date is None:
                raise BadRequest("The date of the LLFC change is blank.")

            llfc_code = req_str("llfc_code")
            llfc = supply.dno.get_llfc_by_code(g.sess, llfc_code, start_date)
            mpan_core = req_str("mpan_core")
            msg = ""
            era = supply.find_era_at(g.sess, start_date)
            if era is not None and era.start_date != start_date:
                era = supply.insert_era_at(g.sess, start_date)
                g.sess.commit()
            for era in supply.find_eras(g.sess, start_date, None):
                if era.imp_mpan_core == mpan_core:
                    if era.imp_llfc.code == llfc.code:
                        msg += (
                            f"The era at {date_format(era.start_date)} already has the "
                            f"import LLFC {llfc.code}. "
                        )
                    else:
                        era.imp_llfc = llfc

                        g.sess.commit()
                        msg += (
                            f"The era at {date_format(era.start_date)} has been "
                            f"successfully updated with the import LLFC {llfc.code}. "
                        )
                elif era.exp_mpan_core == mpan_core:
                    if era.exp_llfc.code == llfc.code:
                        msg += (
                            f"The era at {date_format(era.start_date)} already has the "
                            f"export LLFC {llfc.code}. "
                        )
                    else:
                        era.exp_llfc = llfc

                        g.sess.commit()
                        msg += (
                            f"The era at {date_format(era.start_date)} has been "
                            f"successfully updated with the export LLFC {llfc.code}. "
                        )
            flash(msg)
        return render_template("supply_post.html")

    except BadRequest as e:
        flash(e.description)
        return render_template("supply_post.html")


@e.route("/supplies/<int:supply_id>/eras")
def supply_eras_get(supply_id):
    supply = Supply.get_by_id(g.sess, supply_id)
    last_start_date = parse_date(req_str("last_start_date"))
    era_bundles = get_era_bundles(g.sess, supply, last_start_date)
    return render_template("supply_eras.html", era_bundles=era_bundles, supply=supply)


@e.route("/supplies/<int:supply_id>")
def supply_get(supply_id):
    supply = Supply.get_by_id(g.sess, supply_id)
    era_bundles = get_era_bundles(g.sess, supply)

    RELATIVE_YEAR = relativedelta(years=1)

    now = Datetime.utcnow()
    triad_year = (now - RELATIVE_YEAR).year if now.month < 3 else now.year
    this_month_start = Datetime(now.year, now.month, 1)
    last_month_start = this_month_start - relativedelta(months=1)
    last_month_finish = this_month_start - relativedelta(minutes=30)

    batch_reports = []
    config_contract = Contract.get_non_core_by_name(g.sess, "configuration")
    properties = config_contract.make_properties()
    if "supply_reports" in properties:
        for report_id in properties["supply_reports"]:
            batch_reports.append(Report.get_by_id(g.sess, report_id))

    note = truncated_line = None
    if len(supply.note) == 0:
        supply_note = {"notes": []}
    else:
        try:
            supply_note = loads(supply.note)
        except ZishException:
            supply_note = {
                "notes": [{"body": supply.note, "timestamp": utc_datetime_now()}]
            }

    notes = supply_note["notes"]
    if len(notes) > 0:
        note = notes[-1]
        lines = note["body"].splitlines()
        if len(lines) > 0:
            line0 = lines[0]
            if len(lines) > 1 or len(line0) > 50:
                truncated_line = line0[:50]
    issues = g.sess.scalars(
        select(Issue)
        .where(
            Issue.is_open == true(),
            Issue.properties["supply_ids"].op("@>")(cast([supply_id], JSONB)),
        )
        .order_by(Issue.date_created)
    ).all()

    return render_template(
        "supply.html",
        triad_year=triad_year,
        now=now,
        last_month_start=last_month_start,
        last_month_finish=last_month_finish,
        supply=supply,
        system_properties=properties,
        truncated_line=truncated_line,
        note=note,
        this_month_start=this_month_start,
        batch_reports=batch_reports,
        era_bundles=era_bundles,
        issues=issues,
    )


@e.route("/supplies/<int:supply_id>/months")
def supply_months_get(supply_id):
    supply = Supply.get_by_id(g.sess, supply_id)

    is_import = req_bool("is_import")
    year = req_int("year")
    years = req_int("years")

    month_start = utc_datetime(year - years + 1, 1)
    months = []
    for i in range(12 * years):
        next_month_start = month_start + relativedelta(months=1)
        month_finish = next_month_start - HH

        month_data = {}
        months.append(month_data)

        era = supply.find_era_at(g.sess, month_finish)
        if era is not None:
            mpan_core = era.imp_mpan_core if is_import else era.exp_mpan_core
            if mpan_core is not None:
                month_data["mpan_core"] = mpan_core
                month_data["sc"] = era.imp_sc if is_import else era.exp_sc

        md_kvah = 0
        channel_ids = [
            c.id
            for c in g.sess.query(Channel)
            .join(Era)
            .filter(
                Era.supply == supply,
                Era.start_date <= month_finish,
                or_(Era.finish_date == null(), Era.finish_date >= month_start),
                Channel.imp_related == is_import,
            )
        ]
        s = (
            select(
                cast(
                    func.max(
                        case((Channel.channel_type == "ACTIVE", HhDatum.value), else_=0)
                    ),
                    Float,
                ).label("max_active"),
                cast(
                    func.max(
                        case(
                            (
                                Channel.channel_type.in_(
                                    ("REACTIVE_IMP", "REACTIVE_EXP")
                                ),
                                HhDatum.value,
                            ),
                            else_=0,
                        )
                    ),
                    Float,
                ).label("max_reactive"),
                HhDatum.start_date,
            )
            .join(Channel, HhDatum.channel_id == Channel.id)
            .filter(
                Channel.id.in_(channel_ids),
                HhDatum.start_date >= month_start,
                HhDatum.start_date <= month_finish,
            )
            .group_by(HhDatum.start_date)
        )
        for kwh, kvarh, hh_date in g.sess.execute(s):
            kvah = (kwh**2 + kvarh**2) ** 0.5
            if kvah > md_kvah:
                md_kvah = kvah
                month_data["md_kva"] = 2 * md_kvah
                month_data["md_kvar"] = kvarh * 2
                month_data["md_kw"] = kwh * 2
                month_data["md_pf"] = kwh / kvah
                month_data["md_date"] = hh_date

        total_kwh = (
            g.sess.query(func.sum(HhDatum.value))
            .join(Channel)
            .filter(
                Channel.id.in_(channel_ids),
                Channel.channel_type == "ACTIVE",
                HhDatum.start_date >= month_start,
                HhDatum.start_date <= month_finish,
            )
            .scalar()
        )

        if total_kwh is not None:
            month_data["total_kwh"] = float(total_kwh)

        month_data["start_date"] = month_start
        month_start = next_month_start

    return render_template(
        "supply_months.html",
        supply=supply,
        months=months,
        is_import=is_import,
        now=utc_datetime_now(),
    )


@e.route("/supplies/<int:supply_id>/edit")
def supply_edit_get(supply_id):
    supply = Supply.get_by_id(g.sess, supply_id)
    sources = g.sess.scalars(select(Source).order_by(Source.code))
    generator_types = g.sess.scalars(select(GeneratorType).order_by(GeneratorType.code))

    dno_contract = Contract.get_dno_by_name(g.sess, supply.dno.dno_code)
    dno_rate_script = dno_contract.find_rate_script_at(
        g.sess, supply.eras[-1].start_date
    )
    dno_props = dno_rate_script.make_script()
    allowed_gsp_group_codes = list(dno_props.keys())

    gsp_groups = g.sess.scalars(
        select(GspGroup)
        .where(GspGroup.code.in_(allowed_gsp_group_codes))
        .order_by(GspGroup.code)
    )
    eras = g.sess.scalars(
        select(Era).where(Era.supply == supply).order_by(Era.start_date.desc())
    )
    return render_template(
        "supply_edit.html",
        supply=supply,
        sources=sources,
        generator_types=generator_types,
        gsp_groups=gsp_groups,
        eras=eras,
    )


@e.route("/supplies/<int:supply_id>/edit", methods=["DELETE"])
def supply_edit_delete(supply_id):
    try:
        supply = Supply.get_by_id(g.sess, supply_id)

        site_id = None
        for site_era in supply.eras[-1].site_eras:
            if site_era.is_physical:
                site_id = site_era.site.id
                break

        supply.delete(g.sess)
        g.sess.commit()
        return hx_redirect(f"/sites/{site_id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        sources = g.sess.scalars(select(Source).order_by(Source.code))
        generator_types = g.sess.scalars(
            select(GeneratorType).order_by(GeneratorType.code)
        )
        dno_contract = Contract.get_dno_by_name(g.sess, supply.dno.dno_code)
        dno_rate_script = dno_contract.find_rate_script_at(
            g.sess, supply.eras[-1].start_date
        )
        dno_props = dno_rate_script.make_script()
        allowed_gsp_group_codes = list(dno_props.keys())

        gsp_groups = g.sess.scalars(
            select(GspGroup)
            .where(GspGroup.code.in_(allowed_gsp_group_codes))
            .order_by(GspGroup.code)
        )
        eras = g.sess.scalars(
            select(Era).where(Era.supply == supply).order_by(Era.start_date.desc())
        )
        return make_response(
            render_template(
                "supply_edit.html",
                supply=supply,
                sources=sources,
                generator_types=generator_types,
                gsp_groups=gsp_groups,
                eras=eras,
            ),
            400,
        )


@e.route("/supplies/<int:supply_id>/edit", methods=["PATCH"])
def supply_edit_patch(supply_id):
    try:
        supply = Supply.get_by_id(g.sess, supply_id)

        name = req_str("name")
        source_id = req_int("source_id")
        gsp_group_id = req_int("gsp_group_id")
        source = Source.get_by_id(g.sess, source_id)
        if source.code in ("gen", "gen-grid"):
            generator_type_id = req_int("generator_type_id")
            generator_type = GeneratorType.get_by_id(g.sess, generator_type_id)
        else:
            generator_type = None
        gsp_group = GspGroup.get_by_id(g.sess, gsp_group_id)
        supply.update(name, source, generator_type, gsp_group, supply.dno)
        g.sess.commit()
        return hx_redirect(f"/supplies/{supply.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        sources = g.sess.scalars(select(Source).order_by(Source.code))
        generator_types = g.sess.scalars(
            select(GeneratorType).order_by(GeneratorType.code)
        )
        dno_contract = Contract.get_dno_by_name(g.sess, supply.dno.dno_code)
        dno_rate_script = dno_contract.find_rate_script_at(
            g.sess, supply.eras[-1].start_date
        )
        dno_props = dno_rate_script.make_script()
        allowed_gsp_group_codes = list(dno_props.keys())

        gsp_groups = g.sess.scalars(
            select(GspGroup)
            .where(GspGroup.code.in_(allowed_gsp_group_codes))
            .order_by(GspGroup.code)
        )
        eras = g.sess.scalars(
            select(Era).where(Era.supply == supply).order_by(Era.start_date.desc())
        )
        return make_response(
            render_template(
                "supply_edit.html",
                supply=supply,
                sources=sources,
                generator_types=generator_types,
                gsp_groups=gsp_groups,
                eras=eras,
            ),
            400,
        )


@e.route("/supplies/<int:supply_id>/edit", methods=["POST"])
def supply_edit_post(supply_id):
    try:
        supply = Supply.get_by_id(g.sess, supply_id)

        start_date = req_date("start")
        supply.insert_era_at(g.sess, start_date)
        g.sess.commit()
        return chellow_redirect(f"/supplies/{supply.id}", 303)
    except BadRequest as e:
        g.sess.rollback()
        flash(e.description)
        sources = g.sess.scalars(select(Source).order_by(Source.code))
        generator_types = g.sess.scalars(
            select(GeneratorType).order_by(GeneratorType.code)
        )
        gsp_groups = g.sess.scalars(select(GspGroup).order_by(GspGroup.code))
        eras = g.sess.scalars(
            select(Era).where(Era.supply == supply).order_by(Era.start_date.desc())
        )
        return make_response(
            render_template(
                "supply_edit.html",
                supply=supply,
                sources=sources,
                generator_types=generator_types,
                gsp_groups=gsp_groups,
                eras=eras,
            ),
            400,
        )


@e.route("/supplies/<int:supply_id>/notes")
def supply_notes_get(supply_id):
    supply = Supply.get_by_id(g.sess, supply_id)

    if len(supply.note.strip()) > 0:
        supply_note = loads(supply.note)
    else:
        supply_note = {"notes": []}

    return render_template("supply_notes.html", supply=supply, supply_note=supply_note)


@e.route("/supplies/<int:supply_id>/notes/add")
def supply_note_add_get(supply_id):
    supply = Supply.get_by_id(g.sess, supply_id)
    return render_template("supply_note_add.html", supply=supply)


@e.route("/supplies/<int:supply_id>/notes/add", methods=["POST"])
def supply_note_add_post(supply_id):
    try:
        supply = Supply.get_by_id(g.sess, supply_id)
        body = req_str("body")
        if len(supply.note.strip()) == 0:
            note_dict = {"notes": []}
        else:
            note_dict = loads(supply.note)

        note_dict["notes"].append({"body": body, "timestamp": utc_datetime_now()})
        supply.note = dumps(note_dict)
        g.sess.commit()
        return chellow_redirect(f"/supplies/{supply_id}", 303)
    except BadRequest as e:
        flash(e.description)
        return make_response(
            render_template("supply_note_add.html", supply=supply), 400
        )


@e.route("/supplies/<int:supply_id>/notes/<int:index>/edit")
def supply_note_edit_get(supply_id, index):
    supply = Supply.get_by_id(g.sess, supply_id)
    supply_note = loads(supply.note)
    note = supply_note["notes"][index]
    note["index"] = index
    return render_template("supply_note_edit.html", supply=supply, note=note)


@e.route("/supplies/<int:supply_id>/notes/<int:index>/edit", methods=["DELETE"])
def supply_note_edit_delete(supply_id, index):
    try:
        supply = Supply.get_by_id(g.sess, supply_id)
        supply_note = loads(supply.note)
        del supply_note["notes"][index]
        supply.note = dumps(supply_note)
        g.sess.commit()
        return hx_redirect(f"/supplies/{supply_id}/notes")
    except BadRequest as e:
        flash(e.description)
        supply_note = loads(supply.note)
        note = supply_note["notes"][index]
        note["index"] = index
        return render_template("supply_note_edit.html", supply=supply, note=note)


@e.route("/supplies/<int:supply_id>/notes/<int:index>/edit", methods=["POST"])
def supply_note_edit_post(supply_id, index):
    try:
        supply = Supply.get_by_id(g.sess, supply_id)
        supply_note = loads(supply.note)
        timestamp = req_date("timestamp")
        body = req_str("body")
        note = supply_note["notes"][index]
        note["timestamp"] = timestamp
        note["body"] = body
        supply.note = dumps(supply_note)
        g.sess.commit()
        return chellow_redirect(f"/supplies/{supply_id}/notes", 303)
    except BadRequest as e:
        flash(e.description)
        supply_note = loads(supply.note)
        note = supply_note["notes"][index]
        note["index"] = index
        return render_template("supply_note_edit.html", supply=supply, note=note)


@e.route("/supplies/<int:supply_id>/hh_data")
def supply_hh_data_get(supply_id):
    caches = {}
    months = req_int("months")
    finish_year = req_int("finish_year")
    finish_month = req_int("finish_month")
    supply = Supply.get_by_id(g.sess, supply_id)

    month_pairs = list(
        c_months_u(finish_year=finish_year, finish_month=finish_month, months=months)
    )
    start_date, finish_date = month_pairs[0][0], month_pairs[-1][1]

    era = (
        g.sess.query(Era)
        .filter(
            Era.supply == supply,
            Era.start_date <= finish_date,
            or_(Era.finish_date == null(), Era.finish_date >= start_date),
        )
        .order_by(Era.start_date.desc())
        .first()
    )

    keys = {
        True: {
            "ACTIVE": "import_active",
            "REACTIVE_IMP": "import_reactive_imp",
            "REACTIVE_EXP": "import_reactive_exp",
        },
        False: {
            "ACTIVE": "export_active",
            "REACTIVE_IMP": "export_reactive_imp",
            "REACTIVE_EXP": "export_reactive_exp",
        },
    }

    hh_data = iter(
        g.sess.query(HhDatum)
        .join(Channel)
        .join(Era)
        .filter(
            Era.supply == supply,
            HhDatum.start_date >= start_date,
            HhDatum.start_date <= finish_date,
        )
        .order_by(HhDatum.start_date)
        .options(joinedload(HhDatum.channel))
    )
    hh_lines = []

    hh_datum = next(hh_data, None)
    for hh_date in hh_range(caches, start_date, finish_date):
        hh_line = {"timestamp": hh_date}
        hh_lines.append(hh_line)
        while hh_datum is not None and hh_datum.start_date == hh_date:
            channel = hh_datum.channel
            hh_line[keys[channel.imp_related][channel.channel_type]] = hh_datum
            hh_datum = next(hh_data, None)
    return render_template(
        "supply_hh_data.html",
        supply=supply,
        era=era,
        hh_lines=hh_lines,
        start_date=start_date,
        finish_date=finish_date,
    )


@e.route("/supplies/<int:supply_id>/virtual_bill")
def supply_virtual_bill_get(supply_id):
    supply = Supply.get_by_id(g.sess, supply_id)
    start_date = req_date("start")
    finish_date = req_date("finish")
    fdate = forecast_date()

    net_gbp = 0
    caches = {}
    meras = []

    start_date_ct = to_ct(start_date)
    finish_date_ct = to_ct(start_date)

    for month_start, month_finish in c_months_u(
        start_year=start_date_ct.year,
        start_month=start_date_ct.month,
        finish_year=finish_date_ct.year,
        finish_month=finish_date_ct.month,
    ):
        chunk_start = hh_max(start_date, month_start)
        chunk_finish = hh_min(finish_date, month_finish)

        for era in g.sess.scalars(
            select(Era).where(
                Era.supply == supply,
                Era.imp_mpan_core != null(),
                Era.start_date <= chunk_finish,
                or_(Era.finish_date == null(), Era.finish_date >= chunk_start),
            )
        ):
            block_start = hh_max(era.start_date, chunk_start)
            block_finish = hh_min(era.finish_date, chunk_finish)

            contract = era.imp_supplier_contract
            data_source = SupplySource(
                g.sess, block_start, block_finish, fdate, era, True, caches
            )
            headings = [
                "mpan_core",
                "supplier_contract",
                "account",
                "start date",
                "finish date",
            ]
            data = [
                data_source.mpan_core,
                contract.name,
                data_source.supplier_account,
                data_source.start_date,
                data_source.finish_date,
            ]
            mera = {"headings": headings, "data": data, "skip": False}

            meras.append(mera)
            contract_func(caches, contract, "virtual_bill")(data_source)
            bill = data_source.supplier_bill
            net_gbp += bill["net-gbp"]

            for title in contract_func(caches, contract, "virtual_bill_titles")():
                if title == "consumption-info":
                    del bill[title]
                    continue
                headings.append(title)
                data.append(csv_make_val(bill.get(title)))

            if len(meras) > 1 and meras[-2]["headings"] == mera["headings"]:
                mera["skip"] = True

    return render_template(
        "supply_virtual_bill.html",
        supply=supply,
        start_date=start_date,
        finish_date=finish_date,
        meras=meras,
        net_gbp=net_gbp,
    )


@e.route("/supplies/<int:supply_id>/issues")
def supply_issues_get(supply_id):
    supply = Supply.get_by_id(g.sess, supply_id)
    latest_era = supply.find_last_era(g.sess)
    mop_contracts = g.sess.scalars(
        select(Contract)
        .join(Issue)
        .join(Party)
        .join(MarketRole)
        .where(MarketRole.code.in_(MOP_MARKET_ROLE_CODES))
        .distinct()
        .order_by(Contract.name)
    ).all()
    dc_contracts = g.sess.scalars(
        select(Contract)
        .join(Issue)
        .join(Party)
        .join(MarketRole)
        .where(MarketRole.code.in_(DC_MARKET_ROLE_CODES))
        .distinct()
        .order_by(Contract.name)
    ).all()
    supplier_contracts = g.sess.scalars(
        select(Contract)
        .join(Issue)
        .join(Party)
        .join(MarketRole)
        .where(MarketRole.code == "X")
        .distinct()
        .order_by(Contract.name)
    ).all()
    owners = g.sess.scalars(
        select(User)
        .join(Issue, User.id == cast(Issue.properties["owner_id"], Integer))
        .distinct()
        .order_by(User.username)
    ).all()

    return render_template(
        "supply_issues.html",
        supply=supply,
        latest_era=latest_era,
        mop_contracts=mop_contracts,
        dc_contracts=dc_contracts,
        supplier_contracts=supplier_contracts,
        owners=owners,
    )


@e.route("/tprs")
def tprs_get():
    tprs = g.sess.query(Tpr).order_by(Tpr.code).all()
    return render_template("tprs.html", tprs=tprs)


@e.route("/tprs/<int:tpr_id>")
def tpr_get(tpr_id):
    tpr = Tpr.get_by_id(g.sess, tpr_id)
    clock_intervals = (
        g.sess.query(ClockInterval)
        .filter(ClockInterval.tpr == tpr)
        .order_by(ClockInterval.id)
    )
    return render_template("tpr.html", tpr=tpr, clock_intervals=clock_intervals)


def get_era_bundles(sess, supply, latest_start_date=None):
    era_bundles = []

    eras_q = (
        select(Era)
        .where(Era.supply == supply)
        .order_by(Era.start_date.desc())
        .limit(3)
        .options(
            joinedload(Era.pc),
            joinedload(Era.imp_supplier_contract),
            joinedload(Era.exp_supplier_contract),
            joinedload(Era.ssc),
            joinedload(Era.mtc_participant),
            joinedload(Era.mop_contract),
            joinedload(Era.dc_contract),
            joinedload(Era.imp_llfc),
            joinedload(Era.exp_llfc),
            joinedload(Era.supply).joinedload(Supply.dno),
        )
    )
    if latest_start_date is not None:
        eras_q = eras_q.where(Era.start_date < latest_start_date)
    eras = sess.scalars(eras_q).all()
    for era in eras:
        imp_mpan_core = era.imp_mpan_core
        exp_mpan_core = era.exp_mpan_core
        physical_site = (
            sess.query(Site)
            .join(SiteEra)
            .filter(SiteEra.is_physical == true(), SiteEra.era == era)
            .one()
        )
        other_sites = (
            sess.query(Site)
            .join(SiteEra)
            .filter(SiteEra.is_physical != true(), SiteEra.era == era)
            .all()
        )
        imp_channels = (
            sess.query(Channel)
            .filter(Channel.era == era, Channel.imp_related == true())
            .order_by(Channel.channel_type)
            .all()
        )
        exp_channels = (
            sess.query(Channel)
            .filter(Channel.era == era, Channel.imp_related == false())
            .order_by(Channel.channel_type)
            .all()
        )
        era_bundle = {
            "era": era,
            "physical_site": physical_site,
            "other_sites": other_sites,
            "imp_channels": imp_channels,
            "exp_channels": exp_channels,
            "imp_bills": {"bill_dicts": []},
            "exp_bills": {"bill_dicts": []},
            "dc_bills": {"bill_dicts": []},
            "mop_bills": {"bill_dicts": []},
        }
        era_bundles.append(era_bundle)

        if imp_mpan_core is not None:
            era_bundle["imp_shared_supplier_accounts"] = (
                sess.query(Supply)
                .distinct()
                .join(Era)
                .filter(
                    Supply.id != supply.id,
                    Era.imp_supplier_account == era.imp_supplier_account,
                    Era.imp_supplier_contract == era.imp_supplier_contract,
                )
                .all()
            )
        if exp_mpan_core is not None:
            era_bundle["exp_shared_supplier_accounts"] = (
                sess.query(Supply)
                .join(Era)
                .filter(
                    Era.supply != supply,
                    Era.exp_supplier_account == era.exp_supplier_account,
                    Era.exp_supplier_contract == era.exp_supplier_contract,
                )
                .all()
            )
        if era.pc.code != "00":
            inner_headers = [
                tpr
                for tpr in sess.query(Tpr)
                .join(MeasurementRequirement)
                .filter(MeasurementRequirement.ssc == era.ssc)
                .order_by(Tpr.code)
            ]
            if era.pc.code in ["05", "06", "07", "08"]:
                inner_headers.append(None)
            era_bundle["imp_bills"]["inner_headers"] = inner_headers
            inner_header_codes = [
                tpr.code if tpr is not None else "md" for tpr in inner_headers
            ]

        bills = (
            sess.query(Bill)
            .filter(Bill.supply == supply)
            .order_by(
                Bill.start_date.desc(), Bill.issue_date.desc(), Bill.reference.desc()
            )
            .options(
                joinedload(Bill.batch)
                .joinedload(Batch.contract)
                .joinedload(Contract.party)
                .joinedload(Party.market_role),
                joinedload(Bill.bill_type),
            )
        )
        if era.finish_date is not None and era != eras[0]:
            bills = bills.filter(Bill.start_date <= era.finish_date)
        if era != eras[-1]:
            bills = bills.filter(Bill.start_date >= era.start_date)

        num_outer_cols = 0
        for bill in bills:
            bill_contract = bill.batch.contract
            bill_role_code = bill_contract.party.market_role.code
            if bill_role_code == "X":
                if (
                    exp_mpan_core is not None
                    and bill_contract == era.exp_supplier_contract
                ):
                    bill_group_name = "exp_bills"
                else:
                    bill_group_name = "imp_bills"

            elif bill_role_code in DC_MARKET_ROLE_CODES:
                bill_group_name = "dc_bills"
            elif bill_role_code in MOP_MARKET_ROLE_CODES:
                bill_group_name = "mop_bills"
            else:
                raise BadRequest(
                    f"Bill group name not found for bill_contract_id "
                    f"{bill_contract.id}."
                )

            bill_group = era_bundle[bill_group_name]
            rows_high = 1
            bill_dict = {"bill": bill}
            bill_group["bill_dicts"].append(bill_dict)

            if bill_group_name == "imp_bills" and era.pc.code != "00":
                inner_tpr_map = dict((code, []) for code in inner_header_codes)
                outer_tpr_map = defaultdict(list)

                for read, tpr in (
                    sess.query(RegisterRead, Tpr)
                    .join(Tpr)
                    .filter(RegisterRead.bill == bill)
                    .order_by(Tpr.id, RegisterRead.present_date.desc())
                    .options(
                        joinedload(RegisterRead.previous_type),
                        joinedload(RegisterRead.present_type),
                        joinedload(RegisterRead.tpr),
                    )
                ):
                    tpr_code = "md" if tpr is None else tpr.code
                    try:
                        inner_tpr_map[tpr_code].append(read)
                    except KeyError:
                        outer_tpr_map[tpr_code].append(read)

                rows_high = max(
                    chain(
                        map(len, chain(inner_tpr_map.values(), outer_tpr_map.values())),
                        [rows_high],
                    )
                )

                read_rows = []
                bill_dict["read_rows"] = read_rows

                for i in range(rows_high):
                    inner_reads = []
                    row_dict = {"inner_reads": inner_reads, "outer_reads": []}
                    read_rows.append(row_dict)
                    for tpr_code in inner_header_codes:
                        try:
                            inner_reads.append(inner_tpr_map[tpr_code][i])
                        except IndexError:
                            row_dict["inner_reads"].append(None)

                    for tpr_code, read_list in outer_tpr_map.items():
                        try:
                            row_dict["outer_reads"].append(read_list[i])
                        except IndexError:
                            row_dict["outer_reads"].append(None)

                num_outer_cols = max(num_outer_cols, len(outer_tpr_map))

                bill_dict["rows_high"] = rows_high

        era_bundle["imp_bills"]["num_outer_cols"] = num_outer_cols
        era_bundle["exp_bills"]["num_outer_cols"] = 0

        for bill_group_name in ("imp_bills", "exp_bills", "dc_bills", "mop_bills"):
            b_dicts = list(reversed(era_bundle[bill_group_name]["bill_dicts"]))
            for i, b_dict in enumerate(b_dicts):
                if i < (len(b_dicts) - 1):
                    bill = b_dict["bill"]
                    next_b_dict = b_dicts[i + 1]
                    next_bill = next_b_dict["bill"]
                    if (
                        (
                            bill.start_date,
                            bill.finish_date,
                            bill.kwh,
                            bill.net,
                            bill.vat,
                        )
                        == (
                            next_bill.start_date,
                            next_bill.finish_date,
                            -1 * next_bill.kwh,
                            -1 * next_bill.net,
                            next_bill.vat,
                        )
                        and not ((bill.kwh, bill.net, bill.vat) == (0, 0, 0))
                        and "collapsible" not in b_dict
                    ):
                        b_dict["collapsible"] = True
                        next_b_dict["first_collapsible"] = True
                        next_b_dict["collapsible"] = True
                        b_dict["collapse_id"] = next_b_dict["collapse_id"] = bill.id
    return era_bundles
