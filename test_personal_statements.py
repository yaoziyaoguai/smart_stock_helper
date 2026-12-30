"""真实费率由交割单给出，解析器只核对单据，不访问任何账户。"""

import json
import unittest

import personal_statements as statements


HEADER = "日期,时间,方向,市场,证券代码,委托编号,成交编号,股数,成交价,成交额,佣金,过户费,印花税,其他费用,费用合计,净发生额"
BUYS = [
    "2026-12-09,10:01:00,买入,深A,000001,A01,F01,100,10.00,1000.00,,,,,,",
    "2026-12-09,10:01:02,买入,深A,000001,A01,F02,200,10.10,2020.00,,,,,,",
    "2026-12-09,,合计,深A,000001,A01,,300,,3020.00,5.00,0.01,0,0,5.01,-3025.01",
]
SALE = "2026-12-10,10:03:01,卖出,深A,000001,A02,F03,300,10.50,3150.00,5.00,0.02,1.58,0,6.60,3143.40"


SAMPLE = "\n".join([HEADER, *BUYS, SALE, ""])
ERROR_SAMPLE = (
    "日期\t时间\t方向\t市场\t证券代码\t委托编号\t成交编号\t股数\t成交价\t成交额\t费用合计\t净发生额\n"
    "2026-12-09\t10:01:00\t买入\t深A\t000001\tA01\tF01\t100\t10.00\t1000.00\t1.67\t-1001.67\n"
    "2026-12-09\t10:01:00\t买入\t深A\t000001\tA01\tF01\t100\t10.00\t1000.00\t1.67\t-1001.67\n"
    "2026-12-10\t09:45:00\t卖出\t深A\t000001\tA02\tF04\t100\t10.50\t1050.00\t5.02\t-1044.98\n"
    "2026-12-10\t10:00:00\t买入\t沪A\t600036\tA03\tF05\t100\t\t3000.00\t5.00\t-3005.00\n"
    "2026-12-10\t10:01:00\t未知方向\t沪A\t600036\tA04\tF06\t100\t30.00\t3000.00\t5.00\t-3005.00\n"
)


class StatementParsing(unittest.TestCase):
    def test_binary_formats_mapped_fields_and_invalid_records_never_expose_identity(self):
        sample = SAMPLE
        valid = statements.parse(sample)
        self.assertEqual(valid["errors"], [])
        for content in [
            sample.encode("utf-8-sig"),
            sample.encode("gb18030"),
            sample.replace(",", "\t"),
            "﻿" + sample.replace("\n", "\r\n"),
        ]:
            self.assertEqual(statements.parse(content), valid)
        bad = statements.parse(ERROR_SAMPLE.encode("utf-8"))
        self.assertEqual([e["line"] for e in bad["errors"]], [4, 5, 6])
        a, b = bad["rows"]
        self.assertEqual(a["identity"], valid["rows"][0]["identity"])
        self.assertNotEqual(a["fingerprint"], valid["rows"][0]["fingerprint"])
        self.assertEqual(a["fingerprint"], b["fingerprint"])
        raw = (
            "客户姓名,成交日期,成交时间,证券代码,方向,成交数量,成交价格,成交金额,委托号,成交号,总费用,账号\n"
            "私人,20261210,100301,000001,卖出,300,10.50,3150.00,A02,F03,6.60,private-token-99\n"
            "私人,20261310,100301,=secret-bad,买入,100,10.50,1050,A01,wrong-ref,5,private-token-99"
        )
        result = statements.parse(raw)
        self.assertEqual(result["rows"][0]["identity"], valid["rows"][-1]["identity"])
        self.assertEqual(result["rows"][0]["business_at"], "2026-12-10 10:03:01")
        for private in ("客户姓名", "私人", "private-token-99", "secret-bad", "wrong-ref", "A02", "F03"):
            self.assertNotIn(private, json.dumps(result, ensure_ascii=False))

    def test_unidentified_same_second_trades_keep_multiplicity_and_unknown_fees(self):
        header = "日期,时间,证券代码,方向,股数,成交价,成交额,佣金"
        entry = "2026-12-09,10:01:02,510300,买入,100,4.7460,474.60,0"
        result = statements.parse("\n".join([header, entry, entry]))
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(result["rows"]), 2)
        self.assertEqual(result["rows"][0]["price"], "4.7460")
        self.assertNotEqual(result["digest"], statements.parse(header + "\n" + entry)["digest"])
        for row in result["rows"]:
            for key in ("trade_ref", "identity", "fee_fen", "net_cash_fen"):
                self.assertIsNone(row[key])
            self.assertEqual(row["fees"], dict(commission=0, transfer=None, stamp=None, other=None))

    def test_invalid_or_ambiguous_inputs_block_confirmation(self):
        invalid = [
            "",
            b"\xff",
            HEADER,
            "金额,秘密\n1,2",
            "方向,日期,股数,成交数量\n买入,2026-12-09,100,200",
            HEADER + '\n"未闭合',
            HEADER + "\n" + SALE + ",extra",
            HEADER + "\n" + SALE.replace("3150.00", "3150.001"),
            HEADER + "\n" + SALE.replace("10.50", "10.51"),
            HEADER + "\n" + SALE.replace("000001", "=000001"),
            HEADER + "\n" + SALE.replace("300,10.50", "300.1,10.50"),
            HEADER + "\n" + SALE.replace("深A", "沪A"),
            HEADER + "\n" + SALE.replace("1.58", "1.59"),
            HEADER + "\n" + SALE.replace("6.60", "-6.60"),
            HEADER + "\n" + BUYS[-1],
            "\n".join([HEADER, *BUYS, BUYS[-1]]),
        ]
        for n, text in enumerate(invalid):
            with self.subTest(case=n):
                parsed = statements.parse(text)
                self.assertTrue(parsed["errors"])
                self.assertTrue(all(e["line"] >= 1 and e["reason"] for e in parsed["errors"]))

    def test_equity_and_external_flows_preserve_dates_and_signs(self):
        raw = (
            "日期,方向,证券代码,股数,成交额,净发生额,成交编号\n"
            "2026-12-10,送转,000001,200,,,B1\n"
            "2026-12-10,分红,000001,,200.00,,D1\n"
            "2026-12-11,补税,000001,,20.00,-20.00,T1\n"
            "2026-12-11,入金,,,10000.00,,C1\n"
            "2026-12-11,出金,,,,-500.00,C2"
        )
        report = statements.parse(raw)
        self.assertEqual(report["errors"], [])
        bonus, dividend, tax, deposit, withdrawal = report["rows"]
        self.assertEqual((bonus["business_at"], bonus["quantity"]), ("2026-12-10", 200))
        self.assertEqual([r["kind"] for r in report["rows"]], ["bonus", "dividend", "tax", "deposit", "withdrawal"])
        self.assertEqual(dividend["net_cash_fen"] + tax["net_cash_fen"], 18000)
        self.assertEqual((deposit["net_cash_fen"], withdrawal["net_cash_fen"]), (1000000, -50000))
        self.assertIsNone(deposit["code"])
        self.assertTrue(all(row["side"] is None for row in report["rows"]))
        for wrong in (",出金,,,,1000.00,C2", ",入金,,,,0,C1", ",分红,000001,,,,D1", ",送转,000001,,200,,B1"):
            self.assertTrue(
                statements.parse("日期,方向,证券代码,股数,成交额,净发生额,成交编号\n2026-12-11" + wrong)["errors"]
            )

    def test_amount_conflicts_and_duplicate_detail_totals(self):
        first = BUYS[0].replace("深A", "深市").replace("1000.00,,,,,,", "1000.00,,,,,1.66,-1001.66")
        second = BUYS[1].replace("2020.00,,,,,,", "2020.00,,,,,3.35,-2023.35")
        both = statements.parse("\n".join([HEADER, first, second, BUYS[-1]]))
        self.assertEqual(both["errors"], [])
        self.assertEqual([r["fee_fen"] for r in both["rows"]], [166, 335])
        self.assertEqual(both["digest"], statements.parse("\n".join([HEADER, *BUYS]))["digest"])
        fixed = statements.parse("\n".join([HEADER, first.replace("1.66", "1.67"), second, SALE]))
        self.assertEqual(fixed["errors"], [])
        self.assertEqual(sum(r["net_cash_fen"] for r in fixed["rows"]), 11838)
        self.assertEqual(fixed["rows"][0]["identity"], both["rows"][0]["identity"])
        self.assertNotEqual(fixed["rows"][0]["fingerprint"], both["rows"][0]["fingerprint"])
        self.assertTrue(
            statements.parse("\n".join([HEADER, first.replace("1.66", "1.67"), second, BUYS[-1]]))["errors"]
        )

    def test_market_date_order_and_fill_identify_a_receipt_not_price(self):
        for market, code, expected in [
            ("沪市", "600519", "sh.600519"),
            ("沪A", "600519", "sh.600519"),
            ("深市", "000001", "sz.000001"),
            ("深A", "000001", "sz.000001"),
            ("北市", "832000", "bj.832000"),
        ]:
            result = statements.parse(HEADER + "\n" + SALE.replace("深A,000001", market + "," + code))
            self.assertEqual(result["errors"], [])
            self.assertEqual(result["rows"][0]["code"], expected)
        variants = [
            SALE,
            SALE.replace("深A,000001", "沪市,600519"),
            SALE.replace("12-10", "12-11"),
            SALE.replace("A02", "A03"),
            SALE.replace("F03", "F04"),
        ]
        ids = [r["identity"] for r in statements.parse("\n".join([HEADER, *variants]))["rows"]]
        self.assertEqual(len(set(ids)), 5)

    def test_fee_cent_remainder_does_not_depend_on_line_order(self):
        header = "日期,时间,方向,市场,证券代码,委托编号,股数,成交价,成交额,费用合计"
        a = "2026-12-09,09:35:00,买入,沪市,600036,A,100,20.00,2000,"
        b = "2026-12-09,09:35:00,买入,沪市,600036,A,200,10.00,2000,"
        total = "2026-12-09,,合计,沪市,600036,A,300,,4000,5.01"
        first = statements.parse("\n".join([header, a, b, total]))
        swapped = statements.parse("\n".join([header, total, b, a]))
        self.assertEqual(first["errors"], [])
        self.assertEqual(sum(r["fee_fen"] for r in first["rows"]), 501)
        self.assertEqual(first["digest"], swapped["digest"])

    def test_duplicate_trade_ref_does_not_absorb_another_fee_share(self):
        result = statements.parse("\n".join([HEADER, BUYS[0], *BUYS]))
        self.assertEqual(result["errors"], [])
        first, repeated, second = result["rows"]
        self.assertEqual(first["fingerprint"], repeated["fingerprint"])
        self.assertEqual((first["fee_fen"], repeated["fee_fen"], second["fee_fen"]), (166, 166, 335))
        missing = statements.parse("\n".join([HEADER, BUYS[0], BUYS[1], BUYS[-1].replace("3020.00", "3019.99")]))
        self.assertTrue(missing["errors"])

    def test_order_totals_are_not_fills_and_only_count_once(self):
        raw = "\n".join([HEADER, *BUYS, SALE])
        result = statements.parse(raw)
        self.assertEqual(result["errors"], [])
        first, second, sale = result["rows"]
        self.assertEqual(result["mapping"]["证券代码"], "code")
        self.assertEqual((first["code"], first["price"], second["price"]), ("sz.000001", "10.00", "10.10"))
        self.assertEqual([r["fee_fen"] for r in result["rows"]], [166, 335, 660])
        self.assertEqual([r["net_cash_fen"] for r in result["rows"]], [-100166, -202335, 314340])
        self.assertEqual(sum(r["net_cash_fen"] for r in result["rows"]), 11839)
        self.assertEqual(sale["fees"], dict(commission=500, transfer=2, stamp=158, other=0))
        self.assertNotEqual(first["identity"], second["identity"])
        self.assertEqual(first["order_ref"], second["order_ref"])
        self.assertNotIn("F01", json.dumps(first))
        replay = statements.parse("\n".join([HEADER, SALE, *reversed(BUYS)]))
        self.assertEqual(replay["digest"], result["digest"])
        self.assertEqual(
            [r["fingerprint"] for r in replay["rows"]], [r["fingerprint"] for r in reversed(result["rows"])]
        )

    def test_broker_zero_edit_preamble_excel_wrapper_ignored_repo_xlsx_and_html_xls(self):
        import io
        import zipfile

        # 1) 真实券商多行抬头前言 + Excel 防吞零 ="000001" + 全角市场名 + 非股逆回购/结息自动跳过 + 合并均价显式开启兼容
        broker_raw = (
            "华泰证券客户对账交割单\n"
            "资金账号: 99887766  币种: 人民币\n"
            "查询日期: 2026-12-01 至 2026-12-29\n\n"
            "成交日期,成交时间,业务名称,摘要,交易市场,证券代码,委托号,成交号,发生数量,成交均价,成交金额,手续费,规费,印花税,过户费,清算金额\n"
            '2026-12-09,10:01:02,证券买入,普通买入,深圳Ａ股,="000001",="A01",="F01",300,10.07,3020.00,5.00,0.00,0.00,0.01,-3025.01\n'
            '2026-12-09,14:55:00,质押回购拆出,国债逆回购,上海Ａ股,="204001",="R01",="RF01",1000,2.15,100000.00,1.00,0,0,0,-100001.00\n'
            "2026-12-21,00:00:00,利息归本,活期结息,,,,I01,0,0,12.34,0,0,0,0,12.34\n"
            "合计,,,,,,,,1300,,103032.34\n"
        ).encode("gb18030")
        strict_res = statements.parse(broker_raw)
        self.assertEqual(len(strict_res["errors"]), 1)
        self.assertIn("汇总均价", strict_res["errors"][0]["reason"])
        rounded_res = statements.parse(broker_raw, allow_rounded_avg=True)
        self.assertEqual(rounded_res["errors"], [])
        self.assertEqual(len(rounded_res["rows"]), 1)
        self.assertEqual(rounded_res["rows"][0]["code"], "sz.000001")
        self.assertEqual(rounded_res["rows"][0]["amount_fen"], 302000)
        self.assertEqual(rounded_res["rows"][0]["net_cash_fen"], -302501)
        self.assertEqual(len(rounded_res["ignored"]), 3)
        self.assertNotIn("99887766", json.dumps(rounded_res, ensure_ascii=False))

        # 即使开启 allow_rounded_avg=True，偏离真实均价 0.01 元的错账仍严格拦截
        typo_raw = broker_raw.decode("gb18030").replace("10.07", "10.08").encode("gb18030")
        self.assertTrue(statements.parse(typo_raw, allow_rounded_avg=True)["errors"])

        # 裸公式 =000001 仍被严格拦截（防止 CSV 公式注入绕过）
        bare_formula = HEADER + "\n" + SALE.replace("000001", "=000001")
        self.assertTrue(statements.parse(bare_formula, allow_rounded_avg=True)["errors"])

        # 2) 二进制 .xlsx 工作簿零编辑直导与外部实体拦截
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr(
                "xl/sharedStrings.xml",
                "<sst><si><t>成交日期</t></si><si><t>操作</t></si><si><t>证券代码</t></si>"
                "<si><t>成交股数</t></si><si><t>成交价格</t></si><si><t>成交金额</t></si>"
                "<si><t>总费用</t></si><si><t>实收付</t></si><si><t>普通卖出</t></si><si><t>600519.SH</t></si></sst>",
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                "<worksheet><sheetData>"
                '<row r="1"><c r="A1" t="inlineStr"><is><t>券商导出</t></is></c></row>'
                '<row r="2"><c r="A2" t="s"><v>0</v></c><c r="B2" t="s"><v>1</v></c><c r="C2" t="s"><v>2</v></c>'
                '<c r="D2" t="s"><v>3</v></c><c r="E2" t="s"><v>4</v></c><c r="F2" t="s"><v>5</v></c>'
                '<c r="G2" t="s"><v>6</v></c><c r="H2" t="s"><v>7</v></c></row>'
                '<row r="3"><c r="A3" t="inlineStr"><is><t>2026-12-15</t></is></c>'
                '<c r="B3" t="s"><v>8</v></c><c r="C3" t="s"><v>9</v></c>'
                '<c r="D3"><v>100</v></c><c r="E3"><v>1500.00</v></c><c r="F3"><v>150000.00</v></c>'
                '<c r="G3"><v>80.00</v></c><c r="H3"><v>149920.00</v></c></row>'
                "</sheetData></worksheet>",
            )
        xlsx_res = statements.parse(buf.getvalue())
        self.assertEqual(xlsx_res["errors"], [])
        self.assertEqual(len(xlsx_res["rows"]), 1)
        self.assertEqual((xlsx_res["rows"][0]["code"], xlsx_res["rows"][0]["net_cash_fen"]), ("sh.600519", 14992000))

        # 3) 伪 .xls（GB18030 HTML 表格）零编辑直导
        html_xls = (
            "<html><body><table><tr><td colspan='6'>历史交割单</td></tr>"
            "<tr><th>发生日期</th><th>买卖标志</th><th>股票代码</th><th>成交数量</th><th>成交价格</th><th>成交金额</th></tr>"
            "<tr><td>2026/12/18</td><td>证券买入</td><td>002594</td><td>200</td><td>260.50</td><td>52100.00</td></tr>"
            "</table></body></html>"
        ).encode("gb18030")
        html_res = statements.parse(html_xls)
        self.assertEqual(html_res["errors"], [])
        self.assertEqual((html_res["rows"][0]["code"], html_res["rows"][0]["amount_fen"]), ("sz.002594", 5210000))

        # 4) 带后缀动作的券商逆回购/理财流水（如「国债逆回购拆出」「逆回购购回」）自动识别跳过
        repo_csv = (
            "发生日期,成交时间,业务名称,市场,证券代码,委托编号,成交编号,成交数量,成交均价,成交金额,手续费,发生金额\n"
            "2026-12-15,10:05:12,证券买入,深A,=\"000001\",W1,F1,2000,13.50,27000.00,6.75,-27006.75\n"
            "2026-12-18,14:35:00,国债逆回购拆出,沪A,204001,W2,F2,1000,2.15,100000.00,1.00,-100001.00\n"
        )
        repo_res = statements.parse(repo_csv)
        self.assertEqual(repo_res["errors"], [])
        self.assertEqual(len(repo_res["rows"]), 1)
        self.assertEqual(len(repo_res.get("ignored", [])), 1)

    def test_multi_fee_column_order_invariance_and_ambiguous_summary_rejection(self):
        # 01-A: 经手费与证管费并列且无费用合计/净发生额时，任意列序均相加为 509 分 / -100509 分
        base_hdr = "日期,时间,方向,市场,证券代码,委托编号,成交编号,股数,成交价,成交额,佣金,过户费,印花税,"
        stmt_ab = base_hdr + "经手费,证管费\n2026-12-09,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,0.06,0.02\n"
        stmt_ba = base_hdr + "证管费,经手费\n2026-12-09,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,0.02,0.06\n"
        res_ab = statements.parse(stmt_ab)
        res_ba = statements.parse(stmt_ba)
        self.assertEqual(res_ab["errors"], [])
        self.assertEqual(res_ba["errors"], [])
        self.assertEqual(res_ab["rows"][0]["fee_fen"], 509)
        self.assertEqual(res_ab["rows"][0]["net_cash_fen"], -100509)
        self.assertEqual(res_ab["rows"][0]["fees"], dict(commission=500, transfer=1, stamp=0, other=8))
        self.assertEqual(res_ab["digest"], res_ba["digest"])
        self.assertEqual(res_ab["rows"][0]["fingerprint"], res_ba["rows"][0]["fingerprint"])

        # 01-B: 仅含单项经手费（有值、零值、空值）与卖单、合并均价兼容
        only_hand = base_hdr + "经手费\n2026-12-09,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,0.06\n"
        self.assertEqual(statements.parse(only_hand)["rows"][0]["fee_fen"], 507)
        zero_hand = base_hdr + "经手费\n2026-12-09,10:10:00,卖出,深A,000001,A,T2,100,10,1000,5,0.01,0.50,0\n"
        r_zero = statements.parse(zero_hand)
        self.assertEqual((r_zero["rows"][0]["fee_fen"], r_zero["rows"][0]["net_cash_fen"]), (551, 99449))
        blank_hand = base_hdr + "经手费\n2026-12-09,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,\n"
        r_blank = statements.parse(blank_hand)
        self.assertEqual(r_blank["errors"], [])
        self.assertIsNone(r_blank["rows"][0]["fee_fen"])
        self.assertIsNone(r_blank["rows"][0]["net_cash_fen"])

        # 01-C: 规费/其他费用与经手费/证管费并存：有总费/净额证明包含或独立时精确核对，无总费/净额无法判明包含关系时拦截
        inc_ok = (
            base_hdr
            + "规费,经手费,证管费,费用合计\n2026-12-09,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,0.08,0.06,0.02,5.09\n"
        )
        r_inc = statements.parse(inc_ok)
        self.assertEqual(r_inc["errors"], [])
        self.assertEqual((r_inc["rows"][0]["fee_fen"], r_inc["rows"][0]["net_cash_fen"]), (509, -100509))

        add_ok = (
            base_hdr
            + "其他费用,经手费,证管费,净发生额\n2026-12-09,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,0.10,0.06,0.02,-1005.19\n"
        )
        r_add = statements.parse(add_ok)
        self.assertEqual(r_add["errors"], [])
        self.assertEqual((r_add["rows"][0]["fee_fen"], r_add["rows"][0]["net_cash_fen"]), (519, -100519))

        conflict_tot = (
            base_hdr
            + "其他费用,经手费,证管费,费用合计\n2026-12-09,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,0.10,0.06,0.02,5.15\n"
        )
        self.assertTrue(statements.parse(conflict_tot)["errors"])

        ambig_no_tot = (
            base_hdr
            + "其他费用,经手费,证管费\n2026-12-09,10:10:00,买入,深A,000001,A,T1,100,10,1000,5,0.01,0,0.08,0.06,0.02\n"
        )
        r_ambig = statements.parse(ambig_no_tot)
        self.assertTrue(r_ambig["errors"])
        self.assertIn("无法判定包含关系", r_ambig["errors"][0]["reason"])

    def test_xlsx_multisheet_blocking_sheet_selection_1900_1904_dates_and_zero_pad(self):
        from datetime import date
        import io
        import zipfile

        def build_xlsx(sheet_defs, *, date1904=False):
            out = io.BytesIO()
            ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
            rns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
            pns = "http://schemas.openxmlformats.org/package/2006/relationships"
            n_sh = len(sheet_defs)
            with zipfile.ZipFile(out, "w") as z:
                z.writestr(
                    "[Content_Types].xml",
                    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
                )
                pr = '<workbookPr date1904="1"/>' if date1904 else ""
                sh_tags = "".join(
                    f'<sheet name="{nm}" sheetId="{idx}"{f" state=\"{st}\"" if st else ""} r:id="rId{idx}"/>'
                    for idx, (nm, st, _xml) in enumerate(sheet_defs, 1)
                )
                z.writestr("xl/workbook.xml", f'<workbook xmlns="{ns}" xmlns:r="{rns}">{pr}<sheets>{sh_tags}</sheets></workbook>')
                rel_tags = '<Relationship Id="rStyle" Type="' + rns + '/styles" Target="styles.xml"/>' + "".join(
                    f'<Relationship Id="rId{idx}" Type="{rns}/worksheet" Target="worksheets/sheet{idx}.xml"/>'
                    for idx in range(1, n_sh + 1)
                )
                z.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{pns}">{rel_tags}</Relationships>')
                z.writestr(
                    "xl/styles.xml",
                    f'<styleSheet xmlns="{ns}">'
                    '<numFmts count="1"><numFmt numFmtId="165" formatCode="000000"/></numFmts>'
                    '<cellXfs count="4">'
                    '<xf numFmtId="0"/>'
                    '<xf numFmtId="14" applyNumberFormat="1"/>'
                    '<xf numFmtId="21" applyNumberFormat="1"/>'
                    '<xf numFmtId="165" applyNumberFormat="1"/>'
                    "</cellXfs></styleSheet>",
                )
                for idx, (_nm, _st, body_xml) in enumerate(sheet_defs, 1):
                    z.writestr(f"xl/worksheets/sheet{idx}.xml", f'<worksheet xmlns="{ns}"><sheetData>{body_xml}</sheetData></worksheet>')
            return out.getvalue()

        hdr_cells = "".join(
            f'<c r="{chr(65 + c)}1" t="inlineStr"><is><t>{col}</t></is></c>'
            for c, col in enumerate(["日期", "时间", "方向", "证券代码", "委托编号", "成交编号", "股数", "成交价", "成交额", "费用合计", "净发生额"])
        )
        serial_1900 = (date(2026, 12, 9) - date(1899, 12, 30)).days  # 46365
        time_frac = "0.4166666666666667"  # 10:00:00
        row_num_1900 = (
            f'<row r="1">{hdr_cells}</row>'
            f'<row r="2"><c r="A2" s="1" t="n"><v>{serial_1900}</v></c>'
            f'<c r="B2" s="2" t="n"><v>{time_frac}</v></c>'
            '<c r="C2" t="inlineStr"><is><t>买入</t></is></c>'
            '<c r="D2" s="3" t="n"><v>1</v></c>'
            '<c r="E2" t="inlineStr"><is><t>O1</t></is></c>'
            '<c r="F2" t="inlineStr"><is><t>T1</t></is></c>'
            '<c r="G2"><v>100</v></c><c r="H2"><v>10.00</v></c><c r="I2"><v>1000.00</v></c>'
            '<c r="J2"><v>5.00</v></c><c r="K2"><v>-1005.00</v></c></row>'
        )
        row_txt = (
            f'<row r="1">{hdr_cells}</row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>2026-12-09</t></is></c>'
            '<c r="B2" t="inlineStr"><is><t>10:00:00</t></is></c>'
            '<c r="C2" t="inlineStr"><is><t>买入</t></is></c>'
            '<c r="D2" t="inlineStr"><is><t>000001</t></is></c>'
            '<c r="E2" t="inlineStr"><is><t>O1</t></is></c>'
            '<c r="F2" t="inlineStr"><is><t>T1</t></is></c>'
            '<c r="G2"><v>100</v></c><c r="H2"><v>10.00</v></c><c r="I2"><v>1000.00</v></c>'
            '<c r="J2"><v>5.00</v></c><c r="K2"><v>-1005.00</v></c></row>'
        )
        parsed_num = statements.parse(build_xlsx([("成交1", "", row_num_1900)]))
        parsed_txt = statements.parse(build_xlsx([("成交1", "", row_txt)]))
        self.assertEqual(parsed_num["errors"], [])
        self.assertEqual(parsed_num["rows"][0]["business_at"], "2026-12-09 10:00:00")
        self.assertEqual(parsed_num["rows"][0]["code"], "sz.000001")
        self.assertEqual(parsed_num["digest"], parsed_txt["digest"])

        # 1904 日期基准工作簿解析结果与文本完全一致
        serial_1904 = (date(2026, 12, 9) - date(1904, 1, 1)).days
        row_num_1904 = row_num_1900.replace(f">{serial_1900}<", f">{serial_1904}<")
        parsed_1904 = statements.parse(build_xlsx([("成交1", "", row_num_1904)], date1904=True))
        self.assertEqual(parsed_1904["errors"], [])
        self.assertEqual(parsed_1904["digest"], parsed_txt["digest"])

        # 多工作表（含可见双表、说明+明细、隐藏表）默认拒绝静默仅导第一张，显式指定 sheet_name 可精确导入目标表
        row_day2 = row_txt.replace("2026-12-09", "2026-12-10").replace("O1", "O2").replace("T1", "T2")
        multi_bytes = build_xlsx([("说明", "", '<row r="1"><c r="A1" t="inlineStr"><is><t>导出说明</t></is></c></row>'), ("成交明细", "", row_day2), ("隐藏备份", "hidden", row_txt)])
        blocked = statements.parse(multi_bytes)
        self.assertEqual(blocked["rows"], [])
        self.assertTrue(blocked["errors"])
        self.assertIn("检测到多张非空工作表", blocked["errors"][0]["reason"])
        self.assertEqual([s["name"] for s in blocked["sheets"]], ["说明", "成交明细", "隐藏备份"])
        self.assertTrue(blocked["sheets"][2]["hidden"])

        picked = statements.parse(multi_bytes, sheet_name="成交明细")
        self.assertEqual(picked["errors"], [])
        self.assertEqual(picked["selected_sheet"], "成交明细")
        self.assertEqual(len(picked["rows"]), 1)
        self.assertEqual(picked["rows"][0]["business_at"], "2026-12-10 10:00:00")
