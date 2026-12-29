# Libraries
import pandas as pd
import requests
import ssl
import sys
import warnings
import logging
from urllib3.util.ssl_ import create_urllib3_context
from pathlib import Path
from import_utils import save_dataset
import concurrent.futures
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import urllib3

# Offline compatibility
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from offline_io import track_run, record_series  # noqa: E402
OFFLINE_ENABLED = True

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Suppress warnings
warnings.filterwarnings("ignore")
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

class TLSAdapter(HTTPAdapter):
    """Custom TLS adapter for handling SSL connections."""
    
    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.options |= 0x4
        ctx.check_hostname=True
        ctx.verify_mode = ssl.CERT_REQUIRED
        kwargs['ssl_context'] = ctx
        return super(TLSAdapter, self).init_poolmanager(*args, **kwargs)

def create_session():
    """Create a session with retry logic and TLS configuration."""
    session = requests.Session()
    session.mount('https://', TLSAdapter())
    
    # Configure retry strategy
    retry_strategy = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[500, 502, 503, 504],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    
    return session

def fetch_excel_data(url, description):
    """Fetch Excel data from URL with proper error handling."""
    try:
        session = create_session()
        logger.info(f"Fetching {description} from: {url}")
        response = session.get(url, verify=True)
        response.raise_for_status()
        
        # Try different encodings for Excel files
        try:
            df = pd.read_excel(response.content)
        except UnicodeDecodeError:
            # Try with different encoding if needed
            df = pd.read_excel(response.content, encoding='latin-1')
        
        logger.info(f"Successfully fetched {description}, shape: {df.shape}")
        return df
        
    except Exception as e:
        logger.error(f"Error fetching {description}: {str(e)}")
        raise

def process_fuel_data(df, data_type="current"):
    """Process fuel price data from Excel file."""
    try:
        logger.info(f"Processing {data_type} data with shape: {df.shape}")
        
        # Remove rows where 'Unnamed: 3' is NaN (empty rows)
        df = df[~df['Unnamed: 3'].isna()]
        
        # Set column names from first row
        df.columns = df.iloc[0]
        df = df[1:]
        
        # Filter relevant columns
        df = df.filter(['DATA FINAL', 'PRODUTO', 'PREÇO MÉDIO REVENDA'])
        
        # Create pivot table
        df = pd.pivot_table(
            df, 
            index='DATA FINAL', 
            columns='PRODUTO', 
            values='PREÇO MÉDIO REVENDA', 
            aggfunc='sum'
        )
        df = df.reset_index()
        
        # Handle different column names for historical vs current data
        if data_type == "historical":
            # Historical data has 'ÓLEO DIESEL' (with accent)
            expected_cols = ['DATA FINAL', 'ETANOL HIDRATADO', 'GASOLINA COMUM', 'ÓLEO DIESEL']
        else:
            # Current data has 'OLEO DIESEL' (without accent)
            expected_cols = ['DATA FINAL', 'ETANOL HIDRATADO', 'GASOLINA COMUM', 'OLEO DIESEL']
        
        # Filter columns that exist
        available_cols = [col for col in expected_cols if col in df.columns]
        df = df.filter(available_cols)
        
        # Standardize column names
        column_mapping = {
            'DATA FINAL': 'Date',
            'ETANOL HIDRATADO': 'Hydrous Ethanol',
            'GASOLINA COMUM': 'Gasoline',
            'OLEO DIESEL': 'Diesel',
            'ÓLEO DIESEL': 'Diesel'
        }
        
        df.columns = [column_mapping.get(col, col) for col in df.columns]
        
        logger.info(f"Processed {data_type} data, final shape: {df.shape}")
        return df
        
    except Exception as e:
        logger.error(f"Error processing {data_type} data: {str(e)}")
        raise

def fetch_data_parallel():
    """Fetch both current and historical data in parallel."""
    urls = {
        'current': 'https://www.gov.br/anp/pt-br/assuntos/precos-e-defesa-da-concorrencia/precos/precos-revenda-e-de-distribuicao-combustiveis/shlp/semanal/semanal-brasil-desde-2013.xlsx',
        'historical': 'https://www.gov.br/anp/pt-br/assuntos/precos-e-defesa-da-concorrencia/precos/precos-revenda-e-de-distribuicao-combustiveis/shlp/2001-2012/semanal-brasil-2004-a-2012.xlsx'
    }
    
    results = {}
    
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        # Submit both requests
        future_to_type = {
            executor.submit(fetch_excel_data, url, data_type): data_type 
            for data_type, url in urls.items()
        }
        
        # Collect results
        for future in concurrent.futures.as_completed(future_to_type):
            data_type = future_to_type[future]
            try:
                results[data_type] = future.result()
            except Exception as e:
                logger.error(f"Error fetching {data_type} data: {str(e)}")
                raise
    
    return results

def run():
    """Entry point with Offline compatibility wrapper."""
    with track_run("br_fuel_prices_pump") as stats:
        logger.info("Starting Brazilian fuel pump prices extraction")

        raw_data = fetch_data_parallel()
        df_current = process_fuel_data(raw_data['current'], "current")
        df_historical = process_fuel_data(raw_data['historical'], "historical")

        data = pd.concat([df_current, df_historical], ignore_index=True)
        data = data.sort_values('Date')
        data = data.drop_duplicates(subset=['Date'], keep='last')

        logger.info(f"Combined dataset shape: {data.shape}")

        output_path = save_dataset(data, 'BR_FUEL_PRICES_PUMP.csv', index=False)
        logger.info(f"Data saved successfully to: {output_path}")

        # Compatibility conversion: melt product columns into long with dims.product
        value_cols = [c for c in ("Hydrous Ethanol", "Gasoline", "Diesel") if c in data.columns]
        long = (
            data.melt(id_vars=["Date"], value_vars=value_cols,
                      var_name="product", value_name="value")
            .dropna(subset=["value"])
            .assign(dims=lambda d: d["product"].map(lambda p: {"product": p}))
            .rename(columns={"Date": "date"})
            [["date", "value", "dims"]]
        )
        long["date"] = pd.to_datetime(long["date"]).dt.date
        result = record_series(long, series_id="BR_FUEL_PRICES_PUMP", run_id=stats["run_id"])
        stats["rows_written"] += result.rows_written
        stats["rows_added"]   += result.rows_added
        stats["rows_revised"] += result.rows_revised
        logger.info(
            f"BR_FUEL_PRICES_PUMP compatibility hook: processed {result.rows_written}, "
            f"added {result.rows_added}, revised {result.rows_revised}"
        )


def main():
    """Backwards-compatible alias for run()."""
    return run()


if __name__ == "__main__":
    run()
