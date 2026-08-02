import sys, os
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import app, format_presence_datetime
import json


def test_format_presence_datetime_removes_fractional_seconds():
    result = format_presence_datetime('2024-01-02T03:04:05.678901+00:00')
    assert result['formatted_time'] == '03:04:05'
    assert result['formatted_date'] == '02/01/2024'


def test_api():
    with app.test_client() as client:
        print("Testing student lookup for 2024021018...")
        # L'API devrait maintenant fonctionner avec les tables en MAJUSCULES
        response = client.get('/api/student/2024021018')
        print("Status Code:", response.status_code)
        print("Data:", response.get_json())

if __name__ == "__main__":
    test_api()
