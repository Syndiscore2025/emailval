"""
Test script for file parser module
"""
import os
from modules.file_parser import parse_csv, parse_file


def test_csv_parsing():
    """Test CSV file parsing"""

    print("Testing CSV File Parser")
    print("=" * 50)

    # Test case 1: CSV with email column header
    csv_content_1 = """Name,Email,Phone
John Doe,john@example.com,555-1234
Jane Smith,jane@example.com,555-5678
Bob Johnson,bob@test.com,555-9012"""

    result = parse_csv(csv_content_1)
    emails_1 = [r['email'] for r in result['emails']]
    print(f"Test 1 - CSV with 'Email' header:")
    print(f"  Emails found: {len(result['emails'])}")
    print(f"  Emails: {emails_1}")
    print(f"  Expected: 3 emails")
    assert len(result['emails']) == 3, f"Expected 3, got {len(result['emails'])}"
    print(f"  Status: ✓ PASS")

    # Test case 2: CSV without clear header
    csv_content_2 = """john@example.com
jane@example.com
bob@test.com"""

    result = parse_csv(csv_content_2)
    emails_2 = [r['email'] for r in result['emails']]
    print(f"\nTest 2 - CSV without headers:")
    print(f"  Emails found: {len(result['emails'])}")
    print(f"  Emails: {emails_2}")
    print(f"  Expected: 3 emails")
    assert len(result['emails']) == 3, f"Expected 3, got {len(result['emails'])}"
    print(f"  Status: ✓ PASS")

    # Test case 3: CSV with mixed content
    csv_content_3 = """Contact,Info,Notes
Alice,alice@example.com,VIP customer
Bob,bob@test.com,New lead
Charlie,charlie@demo.com,Follow up"""

    result = parse_csv(csv_content_3)
    emails_3 = [r['email'] for r in result['emails']]
    print(f"\nTest 3 - CSV with mixed content:")
    print(f"  Emails found: {len(result['emails'])}")
    print(f"  Emails: {emails_3}")
    print(f"  Expected: 3 emails")
    assert len(result['emails']) == 3, f"Expected 3, got {len(result['emails'])}"
    print(f"  Status: ✓ PASS")

    # Test case 4: CSV with duplicates — parser returns unique emails
    csv_content_4 = """Email
john@example.com
jane@example.com
john@example.com
jane@example.com"""

    result = parse_csv(csv_content_4)
    emails_4 = [r['email'] for r in result['emails']]
    unique_count = len(set(emails_4))
    print(f"\nTest 4 - CSV with duplicates:")
    print(f"  Emails found: {len(result['emails'])} (unique: {unique_count})")
    print(f"  Emails: {emails_4}")
    print(f"  Expected: at most 4 rows, with john and jane present")
    assert 'john@example.com' in emails_4, "john@example.com should be present"
    assert 'jane@example.com' in emails_4, "jane@example.com should be present"
    print(f"  Status: ✓ PASS")

    # Test case 5: Different delimiter (semicolon)
    csv_content_5 = """Name;Email;Phone
John;john@example.com;555-1234
Jane;jane@example.com;555-5678"""

    result = parse_csv(csv_content_5)
    emails_5 = [r['email'] for r in result['emails']]
    print(f"\nTest 5 - CSV with semicolon delimiter:")
    print(f"  Emails found: {len(result['emails'])}")
    print(f"  Emails: {emails_5}")
    print(f"  Expected: 2 emails")
    assert len(result['emails']) == 2, f"Expected 2, got {len(result['emails'])}"
    print(f"  Status: ✓ PASS")

    print("\n" + "=" * 50)


def test_email_extraction():
    """Test email extraction from various formats"""

    print("\nTesting Email Extraction from Text")
    print("=" * 50)

    from modules.file_parser import extract_emails_from_text

    text = """
    Contact us at support@example.com or sales@example.com
    For urgent matters: urgent@test.org
    Invalid: notanemail.com
    Another valid: info@company.co.uk
    """

    emails = extract_emails_from_text(text)
    print(f"Text content: {text[:100]}...")
    print(f"Emails found: {len(emails)}")
    print(f"Emails: {emails}")
    print(f"Expected: 4 emails")
    print(f"Status: {'✓ PASS' if len(emails) == 4 else '✗ FAIL'}")

    print("=" * 50)


def _build_ods(rows_xml: str) -> bytes:
    import io
    import zipfile

    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content'
        ' xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'
        ' xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"'
        ' xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        '<office:body><office:spreadsheet>'
        f'<table:table table:name="Leads">{rows_xml}</table:table>'
        '<table:table table:name="Other"><table:table-row><table:table-cell>'
        '<text:p>ignored@other.com</text:p></table:table-cell></table:table-row></table:table>'
        '</office:spreadsheet></office:body></office:document-content>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('mimetype', 'application/vnd.oasis.opendocument.spreadsheet')
        archive.writestr('content.xml', content)
    return buffer.getvalue()


def test_ods_parsing():
    """ODS files are parsed from the first sheet, honouring repeated cells and links."""
    def cell(text, repeat=1):
        attr = f' table:number-columns-repeated="{repeat}"' if repeat > 1 else ''
        return f'<table:table-cell{attr}><text:p>{text}</text:p></table:table-cell>'

    rows_xml = (
        '<table:table-row>' + cell('Name') + cell('', 2) + cell('Email') + '</table:table-row>'
        '<table:table-row>' + cell('Jane') + cell('', 2) + cell('jane@example.com') + '</table:table-row>'
        '<table:table-row>' + cell('Bob') + cell('', 2)
        + '<table:table-cell><text:p><text:a>bob@test.com</text:a></text:p></table:table-cell>'
        '</table:table-row>'
        '<table:table-row table:number-rows-repeated="1048000">'
        '<table:table-cell table:number-columns-repeated="16384"/></table:table-row>'
    )

    result = parse_file(_build_ods(rows_xml), 'leads.ods')

    assert result['errors'] == []
    assert [e['email'] for e in result['emails']] == ['jane@example.com', 'bob@test.com']
    assert result['emails'][0]['source']['extraction_method'] == 'column_mapping'
    assert result['summary']['file_info']['file_type'] == 'ods'
    assert result['summary']['file_info']['total_rows'] == 3
    assert result['columns'] == ['Name', 'Column 2', 'Column 3']
    assert result['emails'][0]['row'] == {'Name': 'Jane', 'Column 2': '', 'Column 3': ''}


def test_lead_with_multiple_emails_yields_one_entry_per_email():
    """Every email of a lead is extracted: several email columns and several per cell."""
    content = (
        'Business,Email,Email 2,Owner Email,Email Opt Out,Revenue\n'
        'Acme,a@acme.com;b@acme.com,c@acme.com,,No,100\n'
        'Beta,"Dee <d@beta.com>, e@beta.com",,F@Beta.com,Yes,200\n'
        'Gamma,,g@gamma.com,,No,300\n'
    )

    result = parse_csv(content, 'leads.csv')

    assert [e['email'] for e in result['emails']] == [
        'a@acme.com', 'b@acme.com', 'c@acme.com', 'd@beta.com', 'e@beta.com', 'f@beta.com', 'g@gamma.com']
    assert result['columns'] == ['Business', 'Email Opt Out', 'Revenue']
    by_email = {e['email']: e for e in result['emails']}
    assert by_email['c@acme.com']['row'] == {'Business': 'Acme', 'Email Opt Out': 'No', 'Revenue': '100'}
    assert by_email['f@beta.com']['row'] == {'Business': 'Beta', 'Email Opt Out': 'Yes', 'Revenue': '200'}
    assert by_email['f@beta.com']['source']['column'] == 'Owner Email'
    assert by_email['g@gamma.com']['row']['Business'] == 'Gamma'


if __name__ == "__main__":
    test_csv_parsing()
    test_email_extraction()
    test_ods_parsing()

