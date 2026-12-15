from checkers import bc_foi, bc_oic, ontario_cbl, table_cell, text

HANDLERS = {
    "text": text.run,
    "table_cell": table_cell.run,
    "bc_foi": bc_foi.run,
    "bc_oic": bc_oic.run,
    "ontario_cbl": ontario_cbl.run,
}
