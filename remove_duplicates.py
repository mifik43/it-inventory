import sys

def remove_duplicates(input_file):
    seen = set()
    unique_lines = []
    
    try:
        with open(input_file, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.rstrip('\n\r')
                if line not in seen:
                    seen.add(line)
                    unique_lines.append(line)
        
        with open(input_file, 'w', encoding='utf-8') as f:
            for line in unique_lines:
                f.write(line + '\n')
        print(f"Successfully removed duplicates from {input_file}")
    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    remove_duplicates('цц')
